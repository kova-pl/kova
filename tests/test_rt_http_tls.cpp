#include "keel/runtime/rt_http_tls.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_tls_dyn.h"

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
    keel_http_wire_timeouts(wire.handle, second / 20, partial_head ? second : second / 20);
    if (partial_head) require(keel_tcp_send_str(peers.client.fd, "GET / HTTP/1.1\r\n") > 0, "start header");
    expect_timeout(wire);
}

struct Scratch {
    fs::path path;
    Scratch() {
        std::random_device random;
        for (int attempt = 0; attempt < 8; ++attempt) {
            path = fs::temp_directory_path() / ("keel-http-tls-" + std::to_string(random()));
            if (fs::create_directory(path)) return;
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
        server.get();
    } else {
        require(tls == KEEL_TLS_VERIFICATION_FAILED, "verify client trust and hostname");
        server.get();
    }
}

} // namespace

int main() {
    try {
        test_chunk_codec();
        test_pipelined(false);
        test_pipelined(true);
        test_rejection();
        test_timeout(false);
        test_timeout(true);
        if (const char* disabled = std::getenv("KEEL_TLS_DISABLE"); disabled && std::string_view(disabled) == "1") {
            require(keel_tls_backend_status() == KEEL_TLS_BACKEND_UNAVAILABLE, "TLS disabled by environment");
            std::puts("HTTPS skipped with KEEL_TLS_DISABLE=1");
        } else if (keel_tls_backend_status() == KEEL_TLS_OK) {
            Scratch scratch;
            const auto certs = issue_certs(scratch.path);
            test_https(certs, "localhost", certs.ca, true);
            test_https(certs, "localhost", certs.other, false);
            test_https(certs, "wrong.localhost", certs.ca, false);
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
