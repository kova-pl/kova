#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_net_public.h"
#include "keel/runtime/rt_os_crypto.h"
#include "keel/runtime/rt_tls_dyn.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <filesystem>
#include <fstream>
#include <initializer_list>
#include <optional>
#include <random>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#if defined(__APPLE__) || defined(__linux__)
#include <atomic>
#include <dlfcn.h>
#include <netdb.h>

static std::atomic<unsigned> hostname_lookups{0};

// Observe resolver calls from the statically linked runtime, including its DNS workers.
extern "C" int getaddrinfo(const char* host, const char* service, const addrinfo* hints,
                           addrinfo** addresses) {
    static const auto lookup = reinterpret_cast<decltype(&getaddrinfo)>(dlsym(RTLD_NEXT, "getaddrinfo"));
    if (!lookup) std::abort();
    if (!hints || !(hints->ai_flags & AI_NUMERICHOST)) ++hostname_lookups;
    return lookup(host, service, hints, addresses);
}
#endif

namespace {

namespace fs = std::filesystem;
using namespace std::literals;
constexpr char payload[]{0, 1, 0, 'K', 'E', 'E', 'L', 0};

void require(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

struct Socket {
    int64_t fd;
    explicit Socket(int64_t descriptor) : fd(descriptor) { require(fd >= 0, "open socket"); }
    ~Socket() { keel_tcp_close(fd); }
    Socket(const Socket&) = delete;
    Socket& operator=(const Socket&) = delete;
    void release() { fd = -1; }
};

struct Buffer {
    int64_t handle;
    explicit Buffer(int64_t capacity) : handle(keel_bytes_create(capacity)) {
        require(handle != 0, "allocate Bytes");
    }
    ~Buffer() { keel_bytes_destroy(handle); }
    Buffer(const Buffer&) = delete;
    Buffer& operator=(const Buffer&) = delete;
};

struct TlsConnection {
    int64_t handle;
    TlsConnection(int64_t connection, Socket& socket) : handle(connection) {
        require(handle > 0, "TLS handshake");
        socket.release();
    }
    ~TlsConnection() {
        if (handle > 0) keel_tls_close(handle, 1);
    }
    TlsConnection(const TlsConnection&) = delete;
    TlsConnection& operator=(const TlsConnection&) = delete;
    int32_t close(uint64_t deadline) { return keel_tls_close(std::exchange(handle, 0), deadline); }
};

uint64_t deadline() { return keel_monotonic_now_ns() + 8000000000ULL; }

void test_egress_allowlist() {
    Socket listener(keel_tcp_listen_loopback(0));
    const auto port = keel_tcp_local_port(listener.fd);
    keel_net_egress_policy_t outer, inner;
    const char* bad[]{"[2001:db8::/129]:443"};
    require(!keel_net_egress_push_allowlist(&outer, bad, 1), "reject invalid CIDR prefix");
    require(keel_net_egress_check("evil.com", 443), "default egress is open");

    char wildcard[] = "*.api.local:443";
    const char* outer_entries[]{wildcard};
    require(keel_net_egress_push_allowlist(&outer, outer_entries, 1), "push wildcard allowlist");
    wildcard[0] = '!';
    require(keel_net_egress_check("AUTH.API.LOCAL.", 443) &&
            keel_net_egress_check("store.api.local", 443) &&
            !keel_net_egress_check("api.local", 443) && !keel_net_egress_check("badapi.local", 443) &&
            !keel_net_egress_check("auth.api.local", 80), "wildcard checks label boundaries, port and copied rules");
    const char* inner_entries[]{"auth.api.local:443", "evil.com"};
    require(keel_net_egress_push_allowlist(&inner, inner_entries, 2), "push narrower allowlist");
    require(!keel_net_egress_push_allowlist(&outer, inner_entries, 2), "reject reuse of active policy storage");
    require(keel_net_egress_check("auth.api.local", 443) && !keel_net_egress_check("store.api.local", 443) &&
            !keel_net_egress_check("evil.com", 443), "each active allowlist must admit the target");
    require(keel_tcp_connect_addr("127.0.0.1", port) < 0 && keel_tcp_connect_loopback(port) < 0,
            "both TCP entry points enforce the scoped policy");
    auto captured = keel_cap_snapshot();
    keel_net_egress_pop(&inner);
    require(keel_net_egress_check("store.api.local", 443), "pop restores outer rule set");
    keel_net_egress_pop(&outer);

    const char* elsewhere[]{"evil.com:443"};
    require(keel_net_egress_push_allowlist(&outer, elsewhere, 1), "push invocation allowlist");
    require(keel_net_egress_check("evil.com", 443), "invocation policy allows its own host");
    keel_cap_scope_t closure;
    keel_cap_scope_push(&closure, captured);
    require(!keel_net_egress_check("evil.com", 443), "closure cannot regain egress from unrelated caller policy");
    keel_cap_scope_pop(&closure);
    keel_net_egress_pop(&outer);

    auto* scheduler = keel_ws_sched_create(1, 4);
    require(scheduler && keel_ws_sched_spawn(scheduler, +[](void* arg) {
        const char* entries[]{"evil.com:443"};
        keel_net_egress_policy_t policy;
        keel_cap_scope_t scope;
        if (!keel_net_egress_push_allowlist(&policy, entries, 1)) std::abort();
        keel_cap_scope_push(&scope, *static_cast<keel_attenuation_cap_t*>(arg));
        if (keel_net_egress_check("evil.com", 443)) std::abort();
        keel_cap_scope_pop(&scope);
        keel_net_egress_pop(&policy);
    }, &captured) == KEEL_SPAWN_OK, "spawn closure with captured cap");
    require(keel_ws_sched_wait_idle(scheduler, deadline()), "captured task completes");
    keel_ws_sched_destroy(scheduler);

    const char* networks[]{"127.0.0.0/8", "[2001:db8::/33]:443"};
    require(keel_net_egress_push_allowlist(&outer, networks, 2), "push CIDR allowlist");
    require(keel_net_egress_check("2001:db8:7fff::1", 443) &&
            !keel_net_egress_check("2001:db8:8000::1", 443) &&
            !keel_net_egress_check("2001:db8::1", 80) &&
            keel_net_egress_check("::ffff:127.0.0.1", 443), "CIDR handles partial bytes and IPv4-mapped addresses");
    auto local_rule = "localhost:" + std::to_string(port);
    const char* local[]{local_rule.c_str()};
    require(keel_net_egress_push_allowlist(&inner, local, 1), "intersect loopback rule with CIDR");
    require(keel_net_egress_check("127.0.0.1", port) && !keel_net_egress_check("::1", port),
            "loopback alias obeys the outer address family constraint");
    Socket client(keel_tcp_connect_addr("localhost", port));
    Socket server(keel_tcp_accept(listener.fd));
    keel_net_egress_pop(&inner);
    keel_net_egress_pop(&outer);

    require(!keel_rt_isolate_call(+[](void*) -> int64_t {
        keel_net_egress_policy_t deny;
        if (!keel_net_egress_push_allowlist(&deny, nullptr, 0) || keel_net_egress_check("localhost", 443)) std::abort();
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "unwind egress scope");
        return 0;
    }, nullptr, nullptr, nullptr, nullptr, nullptr), "trap unwinds policy scope");
    require(keel_net_egress_check("localhost", 443), "egress restored on unwind");
}

void test_deny_all_egress() {
    const char* any[]{"0.0.0.0/0", "::/0"};
    keel_net_egress_policy_t outer, inner;
    const auto previous = keel_cap_push_attenuated({KEEL_CAP_NET_EGRESS});
    require(!keel_net_egress_check("127.0.0.1", 443) && !keel_net_egress_check("::1", 443),
            "attenuation without an allowlist denies IPv4 and IPv6 egress");
    require(!keel_net_egress_push_allowlist(&outer, any, 2) &&
            !keel_net_egress_check("127.0.0.1", 443) && !keel_net_egress_check("::1", 443),
            "a first allowlist cannot widen deny-all egress");
    const auto captured = keel_cap_snapshot();
    keel_cap_pop(previous);

    const char* caller[]{"caller.example:443"};
    require(keel_net_egress_push_allowlist(&outer, caller, 1) &&
            keel_net_egress_check("caller.example", 443), "caller's allowlist grants its own host");
    keel_cap_scope_t closure;
    keel_cap_scope_push(&closure, captured);
    require(!(captured.mask & KEEL_CAP_NET_EGRESS) && !keel_net_egress_check("caller.example", 443),
            "a closure captured under deny-all cannot inherit caller egress");
    keel_cap_scope_pop(&closure);

    const auto scoped = keel_cap_push_attenuated({UINT64_MAX});
    keel_net_egress_pop(&outer);
    require(!keel_net_egress_check("caller.example", 443) &&
            !keel_net_egress_push_allowlist(&inner, caller, 1),
            "popping an allowlist cannot widen a capability scope captured under it");
    keel_cap_pop(scoped);
}

void append(Buffer& buffer, std::string_view value) {
    for (unsigned char byte : value) {
        require(keel_bytes_push(buffer.handle, byte) == 1, "append byte");
    }
}

void test_bytes() {
    Buffer buffer(1);
    append(buffer, std::string_view(payload, sizeof(payload)));
    require(keel_bytes_len(buffer.handle) == sizeof(payload), "binary length");
    require(keel_bytes_at(buffer.handle, 0) == 0, "binary NUL");
    require(keel_bytes_at(buffer.handle, -1) == -1, "negative byte index");
    require(keel_bytes_to_str(buffer.handle) == nullptr, "embedded NUL rejection");
    require(keel_bytes_append(buffer.handle, buffer.handle) == 1, "self-append");
    require(keel_bytes_len(buffer.handle) == 2 * sizeof(payload), "self-append length");
    require(std::memcmp(keel_bytes_data(buffer.handle) + sizeof(payload), payload, sizeof(payload)) == 0,
            "self-append bytes");
    const auto slice = keel_bytes_slice(buffer.handle, 3, 7);
    require(slice != 0 && std::strcmp(keel_bytes_to_str(slice), "KEEL") == 0, "slice makes text");
    keel_bytes_destroy(slice);
    require(keel_bytes_slice(buffer.handle, 7, 3) == 0, "invalid slice");
    require(keel_bytes_create(-1) == 0, "negative capacity");

    for (auto invalid : {"\xc0\x80"sv, "\xe2\x82"sv, "\xed\xa0\x80"sv, "\xf4\x90\x80\x80"sv}) {
        Buffer text(0);
        append(text, invalid);
        require(keel_bytes_valid_text(text.handle) == 0, "invalid UTF-8 rejection");
    }
    Buffer utf8(0);
    require(keel_bytes_append_str(utf8.handle, "Keel \xf0\x9f\x8c\x8a") == 1, "append UTF-8");
    require(std::strcmp(keel_bytes_to_str(utf8.handle), "Keel \xf0\x9f\x8c\x8a") == 0, "UTF-8 round trip");
}

void test_network(std::string_view bind_host, std::string_view peer_host, std::string_view connect_host) {
    Socket listener(keel_tcp_listen_addr(bind_host.data(), 0));
    const auto port = keel_net_local_port(listener.fd);
    require(port > 0, "TCP ephemeral port");
    Socket client(keel_tcp_connect_addr(connect_host.data(), port));
    Socket server(keel_tcp_accept(listener.fd));

    Buffer output(1);
    append(output, std::string_view(payload, sizeof(payload)));
    require(keel_net_send_buffer(client.fd, output.handle) == sizeof(payload), "TCP binary write");
    Buffer chunk(sizeof(payload));
    Buffer input(0);
    while (keel_bytes_len(input.handle) < static_cast<int64_t>(sizeof(payload))) {
        require(keel_net_recv_buffer(server.fd, chunk.handle) > 0, "TCP binary read");
        require(keel_bytes_append(input.handle, chunk.handle) == 1, "accumulate TCP chunks");
    }
    require(keel_bytes_eq(input.handle, output.handle) == 1, "TCP NUL payload round trip");
    require(keel_tcp_send_str(server.fd, "x") == 1, "TCP reply");
    require(keel_net_recv_buffer(client.fd, chunk.handle) == 1 && keel_bytes_at(chunk.handle, 0) == 'x',
            "TCP reply received");

    Socket sender(keel_udp_bind_addr(peer_host.data(), 0));
    Socket receiver(keel_udp_bind_addr(bind_host.data(), 0));
    const auto udp_port = keel_net_local_port(receiver.fd);
    require(udp_port > 0, "UDP ephemeral port");
    require(keel_udp_send_to_addr(sender.fd, connect_host.data(), udp_port, "hello", 5) == 5,
            "UDP send to address");
    require(std::strcmp(keel_udp_recv_from(receiver.fd, 16), "hello") == 0, "UDP received");
    require(keel_udp_send_to_addr(receiver.fd, peer_host.data(), keel_net_local_port(sender.fd), "world", 5) == 5,
            "UDP reply");
    require(std::strcmp(keel_udp_recv_from(sender.fd, 16), "world") == 0, "UDP reply received");
}

void test_dns() {
    const std::string_view addresses = keel_net_resolve_host("localhost", 443);
    require(addresses.find("127.0.0.1") != std::string_view::npos ||
            addresses.find("::1") != std::string_view::npos, "offloaded localhost resolution");
    require(*keel_net_resolve_host("", 0) == '\0', "empty host rejected");
    require(*keel_net_resolve_host("localhost", 65536) == '\0', "invalid port rejected");
}

void test_bind_dns_authority() {
    const auto check_denied = [] {
        require(keel_tcp_listen_addr("localhost", 0) < 0 && keel_udp_bind_addr("localhost", 0) < 0,
                "hostname listen and bind require egress authority");
        Socket listener(keel_tcp_listen_addr("127.0.0.1", 0));
        Socket receiver(keel_udp_bind_addr("127.0.0.1", 0));
        require(keel_net_local_port(listener.fd) > 0 && keel_net_local_port(receiver.fd) > 0,
                "numeric listen and bind need only listen authority");
    };
#if defined(__APPLE__) || defined(__linux__)
    const auto before = hostname_lookups.load();
#endif
    auto previous = keel_cap_push_attenuated({KEEL_CAP_NET_LISTEN});
    check_denied();
    keel_cap_pop(previous);

    keel_net_egress_policy_t policy;
    require(keel_net_egress_push_allowlist(&policy, nullptr, 0), "push empty egress allowlist");
    check_denied();
    keel_net_egress_pop(&policy);

    const char* addresses[]{"127.0.0.0/8", "::1"};
    require(keel_net_egress_push_allowlist(&policy, addresses, 2), "push IP-only egress allowlist");
    check_denied();
    keel_net_egress_pop(&policy);
#if defined(__APPLE__) || defined(__linux__)
    require(hostname_lookups.load() == before, "denied hostname binds never invoke the DNS resolver");
#endif

    const char* names[]{"localhost"};
    require(keel_net_egress_push_allowlist(&policy, names, 1), "allow localhost lookups");
    Socket listener(keel_tcp_listen_addr("localhost", 0));
    Socket receiver(keel_udp_bind_addr("localhost", 0));
    keel_net_egress_pop(&policy);
#if defined(__APPLE__) || defined(__linux__)
    require(hostname_lookups.load() == before + 2, "allowed hostname binds invoke the DNS resolver");
#endif
}

void set_test_env(const char* name, const std::optional<std::string>& value) {
#if defined(_WIN32)
    const int status = _putenv_s(name, value ? value->c_str() : "");
#else
    const int status = value ? setenv(name, value->c_str(), 1) : unsetenv(name);
#endif
    require(status == 0, "set TLS test environment");
}

void test_disabled() {
    const char* previous = std::getenv("KEEL_TLS_DISABLE");
    const std::optional<std::string> saved = previous ? std::optional<std::string>(previous) : std::nullopt;
    set_test_env("KEEL_TLS_DISABLE", std::string("1"));
    require(keel_tls_backend_status() == KEEL_TLS_BACKEND_UNAVAILABLE, "TLS disabled status");
    require(keel_tls_connect_fd(-1, "localhost", nullptr, 0) == KEEL_TLS_BACKEND_UNAVAILABLE,
            "disabled TLS client reports typed status");
    require(keel_tls_accept_fd(-1, "", "", 0) == KEEL_TLS_BACKEND_UNAVAILABLE,
            "disabled TLS server reports typed status");
    set_test_env("KEEL_TLS_DISABLE", saved);
}

struct Scratch {
    fs::path path;
    Scratch() {
        std::random_device random;
        for (int attempt = 0; attempt < 8; ++attempt) {
            path = fs::temp_directory_path() / ("keel-net-tls-" + std::to_string(random()));
            if (fs::create_directory(path)) {
#if !defined(_WIN32)
                fs::permissions(path, fs::perms::owner_all);
#endif
                return;
            }
        }
        throw std::runtime_error("create temporary certificate directory");
    }
    ~Scratch() {
        std::error_code error;
        fs::remove_all(path, error);
    }
};

std::optional<int64_t> openssl_exit_code(const std::string& program, const fs::path& log,
                                         std::initializer_list<std::string> arguments) {
    std::vector<const char*> argv{program.c_str()};
    for (const auto& argument : arguments) argv.push_back(argument.c_str());
    argv.push_back(nullptr);

    keel_process_output_t output{};
    // Keep the subprocess deadline independent of the server's handshake deadline.
    if (keel_process_run(argv.data(), 128 * 1024, 12'000'000'000ULL, nullptr, &output) != 0) {
        return std::nullopt;
    }
    std::ofstream details(log, std::ios::binary | std::ios::app);
    for (const auto* bytes : {&output.stdout_bytes, &output.stderr_bytes}) {
        if (bytes->len != 0) {
            details.write(reinterpret_cast<const char*>(bytes->data), static_cast<std::streamsize>(bytes->len));
        }
    }
    const bool timed_out = output.timed_out;
    const auto signal = output.signal_num;
    const auto exit_code = output.exit_code;
    keel_process_output_destroy(&output);
    require(!timed_out, "TLS test subprocess timed out");
    require(signal == 0, "TLS test subprocess terminated by a signal");
    return exit_code;
}

bool openssl_call(const std::string& program, const fs::path& log,
                  std::initializer_list<std::string> arguments) {
    return openssl_exit_code(program, log, arguments) == 0;
}

std::string openssl_cli(const fs::path& log) {
    constexpr const char* candidates[]{
#if defined(__APPLE__)
        "/opt/homebrew/opt/openssl@3/bin/openssl", "/usr/local/opt/openssl@3/bin/openssl",
#elif defined(_WIN32)
        "C:/Program Files/OpenSSL-Win64/bin/openssl.exe",
#endif
        "openssl",
    };
    for (const char* binary : candidates) {
        if (openssl_call(binary, log, {"version"})) return binary;
    }
    return {};
}

struct Certificates {
    std::string ca;
    std::string other_ca;
    std::string leaf;
    std::string key;
    std::string client_chain;
    std::string client_key;
    std::string untrusted_client;
    std::string untrusted_key;
};

Certificates create_certificates(const fs::path& directory, const fs::path& log, const std::string& openssl) {
    const auto conf = (directory / "openssl.conf").string();
    const auto ca = (directory / "ca.pem").string();
    const auto ca_key = (directory / "ca-key.pem").string();
    const auto other_ca = (directory / "other-ca.pem").string();
    const auto other_ca_key = (directory / "other-ca-key.pem").string();
    const auto leaf = (directory / "localhost.pem").string();
    const auto key = (directory / "localhost-key.pem").string();
    const auto issuer = (directory / "client-issuer.pem").string();
    const auto issuer_key = (directory / "client-issuer-key.pem").string();
    const auto client = (directory / "client.pem").string();
    const auto client_key = (directory / "client-key.pem").string();
    const auto client_chain = (directory / "client-chain.pem").string();
    const auto untrusted = (directory / "untrusted-client.pem").string();
    const auto untrusted_key = (directory / "untrusted-client-key.pem").string();
    std::ofstream script(conf);
    script << "[req]\ndistinguished_name=dn\n[dn]\n[ca]\n"
              "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
              "subjectKeyIdentifier=hash\n"
              "[server]\nbasicConstraints=critical,CA:FALSE\n"
              "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
              "subjectAltName=DNS:localhost,IP:127.0.0.1\n"
              "[client]\nbasicConstraints=critical,CA:FALSE\n"
              "keyUsage=critical,digitalSignature\nextendedKeyUsage=clientAuth\n";
    script.close();
    require(script.good(), "write OpenSSL config");
    const auto make_ca = [&](const std::string& cert, const std::string& private_key, const char* subject) {
        require(openssl_call(openssl, log, {"req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                                           "-sha256", "-config", conf, "-extensions", "ca", "-subj", subject,
                                           "-keyout", private_key, "-out", cert}), "generate test CA");
    };
    make_ca(ca, ca_key, "/CN=Keel Test CA");
    make_ca(other_ca, other_ca_key, "/CN=Keel Other CA");
    const auto make_signed = [&](const std::string& cert, const std::string& private_key,
                                 const char* subject, const char* extensions, const char* serial,
                                 const std::string& signing_ca, const std::string& signing_key) {
        const auto csr = cert + ".csr";
        require(openssl_call(openssl, log, {"req", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256",
                                           "-config", conf, "-subj", subject, "-keyout", private_key,
                                           "-out", csr}), "generate test CSR");
        require(openssl_call(openssl, log, {"x509", "-req", "-in", csr, "-CA", signing_ca,
                                           "-CAkey", signing_key, "-set_serial", serial, "-days", "1",
                                           "-sha256", "-extfile", conf, "-extensions", extensions,
                                           "-out", cert}), "sign test certificate");
    };
    make_signed(leaf, key, "/CN=localhost", "server", "2", ca, ca_key);
    make_signed(issuer, issuer_key, "/CN=Keel Client Issuer", "ca", "3", ca, ca_key);
    make_signed(client, client_key, "/CN=keel-client", "client", "2", issuer, issuer_key);
    make_signed(untrusted, untrusted_key, "/CN=keel-untrusted", "client", "2", other_ca, other_ca_key);

    std::ifstream client_pem(client, std::ios::binary);
    std::ifstream issuer_pem(issuer, std::ios::binary);
    std::ofstream chain_pem(client_chain, std::ios::binary);
    chain_pem << client_pem.rdbuf() << issuer_pem.rdbuf();
    chain_pem.close();
    require(chain_pem.good(), "write leaf-first client certificate chain");
    return {ca, other_ca, leaf, key, client_chain, client_key, untrusted, untrusted_key};
}

void write_tls(int64_t stream, std::string_view bytes, uint64_t until) {
    while (!bytes.empty()) {
        const auto count = keel_tls_write(stream, bytes.data(), static_cast<int64_t>(bytes.size()), until);
        require(count > 0 && static_cast<size_t>(count) <= bytes.size(), "TLS write progress");
        bytes.remove_prefix(static_cast<size_t>(count));
    }
}

std::string read_tls(int64_t stream, size_t size, uint64_t until) {
    std::string bytes(size, '\0');
    size_t position = 0;
    while (position < bytes.size()) {
        const auto count = keel_tls_read(stream, bytes.data() + position, static_cast<int64_t>(size - position), until);
        require(count > 0 && static_cast<size_t>(count) <= size - position, "TLS read progress");
        position += static_cast<size_t>(count);
    }
    return bytes;
}

void test_tls_case(const Certificates& certs, const char* host, const char* ca_file, bool trusted) {
    Socket listener(keel_tcp_listen_addr("127.0.0.1", 0));
    Socket client(keel_tcp_connect_addr("127.0.0.1", keel_net_local_port(listener.fd)));
    const auto until = deadline();
    std::string transfer;
    for (int i = 0; i < 8192; ++i) transfer.append(payload, sizeof(payload));

    std::exception_ptr server_failure;
    std::jthread server([&] {
        try {
            Socket peer(keel_tcp_accept(listener.fd));
            const auto result = keel_tls_accept_fd(peer.fd, certs.leaf.c_str(), certs.key.c_str(), until);
            if (!trusted) {
                require(result == KEEL_TLS_HANDSHAKE_FAILED, "server observed rejection alert");
                return;
            }
            TlsConnection stream(result, peer);
            require(keel_tls_peer_cn(stream.handle, nullptr, 0) == KEEL_TLS_VERIFICATION_FAILED,
                    "legacy server has no verified client identity");
            require(read_tls(stream.handle, transfer.size(), until) == transfer, "server binary TLS payload");
            write_tls(stream.handle, transfer, until);
            require(stream.close(until) == KEEL_TLS_OK, "server close_notify");
        } catch (...) {
            server_failure = std::current_exception();
        }
    });

    const auto result = keel_tls_connect_fd(client.fd, host, ca_file, until);
    if (trusted) {
        TlsConnection stream(result, client);
        require(keel_tls_read(stream.handle, nullptr, 0, until) == 0 &&
                    keel_tls_write(stream.handle, nullptr, 0, until) == 0,
                "empty TLS transfers do not consume data");
        require(keel_tls_read(stream.handle, nullptr, 1, until) == KEEL_TLS_IO_FAILED &&
                    keel_tls_write(stream.handle, nullptr, 1, until) == KEEL_TLS_IO_FAILED,
                "nonempty TLS transfers require a buffer");
        write_tls(stream.handle, transfer, until);
        require(read_tls(stream.handle, transfer.size(), until) == transfer, "client binary TLS echo");
        char byte = 0;
        require(keel_tls_read(stream.handle, &byte, 1, until) == 0, "close_notify verified as EOF");
        (void)stream.close(until);
    } else {
        require(result == KEEL_TLS_VERIFICATION_FAILED, "client certificate verification rejection");
    }
    server.join();
    if (server_failure) std::rethrow_exception(server_failure);
}

void require_peer_cn(int64_t handle, std::string_view expected) {
    const auto length = static_cast<int64_t>(expected.size());
    require(keel_tls_peer_cn(handle, nullptr, 0) == length, "query verified peer CN size");
    std::string name(expected.size() + 1, '?');
    require(keel_tls_peer_cn(handle, name.data(), length) == KEEL_TLS_BAD_CONFIG &&
                name == std::string(name.size(), '?'), "undersized peer CN buffer remains untouched");
    require(keel_tls_peer_cn(handle, name.data(), length + 1) == length &&
                name.back() == '\0' && std::string_view(name.data(), expected.size()) == expected,
            "copy the verified leaf CN with a NUL terminator");
}

void test_mtls_case(const Certificates& certs, const char* client_ca, const char* cert, const char* key,
                    std::string_view expected_cn) {
    Socket listener(keel_tcp_listen_addr("127.0.0.1", 0));
    const auto port = keel_net_local_port(listener.fd);
    Socket client(keel_tcp_connect_addr("127.0.0.1", port));
    const auto until = deadline();
    std::exception_ptr server_failure;
    std::jthread server([&] {
        try {
            Socket peer(keel_tcp_accept(listener.fd));
            const auto result = keel_tls_accept_fd_ex(peer.fd, certs.leaf.c_str(), certs.key.c_str(),
                                                      client_ca, KEEL_TLS_VERSION_1_3, until);
            if (expected_cn.empty() && result <= 0) {
                require(result == KEEL_TLS_VERIFICATION_FAILED, "server rejected client verification");
                require(keel_net_local_port(peer.fd) == port, "failed mTLS leaves socket owned by caller");
                return;
            }
            TlsConnection stream(result, peer);
            require(!expected_cn.empty(), "server accepted an unauthorized client certificate");
            require_peer_cn(stream.handle, expected_cn);
            write_tls(stream.handle, "verified", until);
            require(stream.close(until) == KEEL_TLS_OK, "mTLS server close_notify");
        } catch (...) {
            server_failure = std::current_exception();
        }
    });

    const auto result = keel_tls_connect_fd_ex(client.fd, "localhost", certs.ca.c_str(), cert, key,
                                               KEEL_TLS_VERSION_1_3, until);
    if (!expected_cn.empty()) {
        TlsConnection stream(result, client);
        require_peer_cn(stream.handle, "localhost");
        require(read_tls(stream.handle, 8, until) == "verified", "data after mutual verification");
    } else if (result > 0) {
        // The TLS 1.3 client can finish locally before receiving the rejection alert.
        TlsConnection stream(result, client);
        char byte;
        require(keel_tls_read(stream.handle, &byte, 1, until) == KEEL_TLS_IO_FAILED,
                "client receives a TLS 1.3 rejection before any application data");
    } else {
        require(result == KEEL_TLS_HANDSHAKE_FAILED, "client observes the server's handshake rejection");
    }
    server.join();
    if (server_failure) std::rethrow_exception(server_failure);
}

void test_mtls_bad_config(const Certificates& certs) {
    Socket listener(keel_tcp_listen_addr("127.0.0.1", 0));
    const auto port = keel_net_local_port(listener.fd);
    Socket client(keel_tcp_connect_addr("127.0.0.1", port));
    Socket peer(keel_tcp_accept(listener.fd));
    const std::pair<const char*, const char*> invalid_credentials[]{
        {"", nullptr},
        {nullptr, ""},
        {"", ""},
        {certs.client_chain.c_str(), nullptr},
        {nullptr, certs.client_key.c_str()},
        {certs.client_chain.c_str(), ""},
        {"", certs.client_key.c_str()},
    };
    for (const auto& [cert, key] : invalid_credentials) {
        require(keel_tls_connect_fd_ex(client.fd, "localhost", certs.ca.c_str(), cert, key,
                                       KEEL_TLS_VERSION_1_3, 1) == KEEL_TLS_BAD_CONFIG,
                "reject missing or empty client credential paths before checking the deadline");
    }
    const auto until = deadline();
    require(keel_tls_connect_fd_ex(client.fd, "localhost", certs.ca.c_str(), certs.client_chain.c_str(),
                                   certs.untrusted_key.c_str(), KEEL_TLS_VERSION_1_3, until) == KEEL_TLS_BAD_CONFIG,
            "reject mismatched client private key");
    require(keel_tls_accept_fd_ex(peer.fd, certs.leaf.c_str(), certs.key.c_str(), "", KEEL_TLS_VERSION_1_3,
                                  until) == KEEL_TLS_BAD_CONFIG, "require an explicit nonempty client trust path");
    require(keel_tls_accept_fd_ex(peer.fd, certs.leaf.c_str(), certs.key.c_str(), nullptr, 0,
                                  until) == KEEL_TLS_BAD_CONFIG, "reject invalid minimum TLS version");
}

void test_tls12_client(const Certificates& certs, const std::string& openssl, const fs::path& log,
                       bool require_tls13) {
    Socket listener(keel_tcp_listen_addr("127.0.0.1", 0));
    const auto address = "127.0.0.1:" + std::to_string(keel_net_local_port(listener.fd));
    const auto until = deadline();
    std::exception_ptr server_failure;
    std::jthread server([&] {
        try {
            require(keel_reactor_wait_fd(keel_default_reactor(), static_cast<intptr_t>(listener.fd),
                                         KEEL_REACTOR_READ, nullptr, until) == KEEL_IO_OK,
                    "TLS 1.2 test client connects before the deadline");
            Socket peer(keel_tcp_accept(listener.fd));
            const auto result = require_tls13
                ? keel_tls_accept_fd_ex(peer.fd, certs.leaf.c_str(), certs.key.c_str(), nullptr,
                                        KEEL_TLS_VERSION_1_3, until)
                : keel_tls_accept_fd(peer.fd, certs.leaf.c_str(), certs.key.c_str(), until);
            if (require_tls13 && result <= 0) {
                require(result == KEEL_TLS_HANDSHAKE_FAILED, "TLS 1.3 minimum rejects TLS 1.2 ClientHello");
                return;
            }
            TlsConnection stream(result, peer);
            require(!require_tls13, "a TLS 1.2-only client bypassed the explicit TLS 1.3 minimum");
            write_tls(stream.handle, "legacy TLS 1.2\n", until);
            require(stream.close(until) == KEEL_TLS_OK, "legacy server close_notify");
        } catch (...) {
            server_failure = std::current_exception();
        }
    });
    const auto exit_code = openssl_exit_code(openssl, log, {"s_client", "-connect", address, "-tls1_2", "-ign_eof",
                                                             "-CAfile", certs.ca, "-verify_return_error"});
    server.join();
    if (server_failure) std::rethrow_exception(server_failure);
    require(exit_code.has_value() && (*exit_code == 0) == !require_tls13,
            "TLS 1.2 client observes the selected protocol floor");
}

void test_tls_timeout(const Certificates& certs) {
    Socket listener(keel_tcp_listen_addr("127.0.0.1", 0));
    Socket client(keel_tcp_connect_addr("127.0.0.1", keel_net_local_port(listener.fd)));
    Socket peer(keel_tcp_accept(listener.fd));
    const auto until = keel_monotonic_now_ns() + 150000000ULL;
    require(keel_tls_connect_fd(client.fd, "localhost", certs.ca.c_str(), until) == KEEL_TLS_TIMED_OUT,
            "handshake timed out waiting for peer");
}

void test_tls() {
    if (keel_tls_backend_status() != KEEL_TLS_OK) {
        std::puts("TLS exchange skipped: OpenSSL 3 backend unavailable");
        return;
    }
    Scratch scratch;
    const auto log = scratch.path / "openssl.log";
    const auto openssl = openssl_cli(log);
    if (openssl.empty()) {
        std::puts("TLS exchange skipped: OpenSSL CLI unavailable");
        return;
    }
    Certificates certs;
    try {
        certs = create_certificates(scratch.path, log, openssl);
    } catch (const std::exception&) {
        std::ifstream details(log);
        std::string line;
        while (std::getline(details, line)) std::fprintf(stderr, "%s\n", line.c_str());
        throw;
    }
    test_tls_case(certs, "localhost", certs.ca.c_str(), true);
    test_tls_case(certs, "127.0.0.1", certs.ca.c_str(), true);
    test_tls_case(certs, "localhost", nullptr, false);
    test_tls_case(certs, "wrong.localhost", certs.ca.c_str(), false);
    // Trust the issuing CA by default, then supply a different CA explicitly.
    const char* previous = std::getenv("SSL_CERT_FILE");
    const std::optional<std::string> saved = previous ? std::optional<std::string>(previous) : std::nullopt;
    set_test_env("SSL_CERT_FILE", certs.ca);
    test_tls_case(certs, "localhost", nullptr, true);
    test_tls_case(certs, "localhost", certs.other_ca.c_str(), false);
    set_test_env("SSL_CERT_FILE", saved);
    test_mtls_bad_config(certs);
    test_mtls_case(certs, certs.ca.c_str(), certs.client_chain.c_str(), certs.client_key.c_str(), "keel-client");
    test_mtls_case(certs, certs.ca.c_str(), nullptr, nullptr, {});
    test_mtls_case(certs, certs.ca.c_str(), certs.untrusted_client.c_str(), certs.untrusted_key.c_str(), {});
    test_mtls_case(certs, certs.other_ca.c_str(), certs.untrusted_client.c_str(), certs.untrusted_key.c_str(),
                   "keel-untrusted");
    test_tls12_client(certs, openssl, log, false);
    test_tls12_client(certs, openssl, log, true);
    test_tls_timeout(certs);
}

} // namespace

int main() {
    try {
        test_bytes();
        test_egress_allowlist();
        test_deny_all_egress();
        test_bind_dns_authority();
        test_dns();
        test_network("0.0.0.0", "127.0.0.1", "localhost");
        test_network("::", "::1", "::1");
        test_disabled();
        test_tls();
        std::puts("Bytes, public TCP/UDP, DNS, and dynamic TLS tests passed");
    } catch (const std::exception& error) {
        std::fprintf(stderr, "FAIL: %s\n", error.what());
        return 1;
    }
    return 0;
}
