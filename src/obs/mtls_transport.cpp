#include "keel/obs/mtls_transport.hpp"

#include <algorithm>
#include <cerrno>
#include <climits>
#include <cstring>
#include <stdexcept>
#include <utility>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#ifdef _MSC_VER
#pragma comment(lib, "Ws2_32.lib")
#endif
#else
#include <arpa/inet.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <netdb.h>
#include <poll.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#endif

namespace keel::obs {
namespace {

using Bytes = std::span<const std::byte>;
using Buffer = std::span<std::byte>;
using Clock = std::chrono::steady_clock;
using Deadline = Clock::time_point;

#ifdef _WIN32
using SocketHandle = SOCKET;
using AddressSize = int;
using PollSocket = WSAPOLLFD;
constexpr auto invalid_socket = INVALID_SOCKET;
using Module = HMODULE;
auto load_module(std::filesystem::path path) {
    return ::LoadLibraryExW(path.make_preferred().c_str(), nullptr,
                           LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
}
void unload_module(Module module) { ::FreeLibrary(module); }
auto symbol(Module module, const char* name) { return ::GetProcAddress(module, name); }
int socket_error() { return ::WSAGetLastError(); }
bool interrupted(int code) { return code == WSAEINTR; }
bool would_block(int code) { return code == WSAEWOULDBLOCK; }
bool connecting(int code) { return would_block(code) || code == WSAEINPROGRESS; }
#else
using SocketHandle = int;
using AddressSize = socklen_t;
using PollSocket = pollfd;
constexpr auto invalid_socket = -1;
using Module = void*;
auto load_module(const std::filesystem::path& path) { return ::dlopen(path.c_str(), RTLD_NOW | RTLD_LOCAL); }
void unload_module(Module module) { ::dlclose(module); }
auto symbol(Module module, const char* name) { return ::dlsym(module, name); }
int socket_error() { return errno; }
bool interrupted(int code) { return code == EINTR; }
bool would_block(int code) { return code == EAGAIN || code == EWOULDBLOCK; }
bool connecting(int code) { return code == EINPROGRESS || interrupted(code); }
#endif

struct Socket {
    SocketHandle fd = invalid_socket;
    explicit Socket(SocketHandle value = invalid_socket) : fd(value) {}
    Socket(Socket&& other) noexcept : fd(std::exchange(other.fd, invalid_socket)) {}
    ~Socket() {
        if (fd != invalid_socket) {
#ifdef _WIN32
            ::closesocket(fd);
#else
            ::close(fd);
#endif
        }
    }
    explicit operator bool() const { return fd != invalid_socket; }
};

bool sockets_ready() {
#ifdef _WIN32
    static const bool ready = [] {
        WSADATA data{};
        return ::WSAStartup(MAKEWORD(2, 2), &data) == 0;
    }();
    return ready;
#else
    return true;
#endif
}

bool prepare_socket(SocketHandle fd) {
#ifdef _WIN32
    unsigned long enabled = 1;
    return ::SetHandleInformation(reinterpret_cast<HANDLE>(fd), HANDLE_FLAG_INHERIT, 0) != 0 &&
           ::ioctlsocket(fd, FIONBIO, &enabled) == 0;
#else
    if (::fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || ::fcntl(fd, F_SETFL, O_NONBLOCK) < 0) return false;
#ifdef SO_NOSIGPIPE
    const int enabled = 1;
    return ::setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) == 0;
#else
    return true;
#endif
#endif
}

Deadline deadline_after(std::chrono::milliseconds timeout) {
    return Clock::now() + std::clamp(timeout, std::chrono::milliseconds::zero(),
                                    std::chrono::milliseconds(INT_MAX));
}

bool wait_socket(SocketHandle fd, short events, Deadline deadline) {
    for (;;) {
        const auto left = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now());
        PollSocket pfd{fd, events, 0};
        const auto millis = static_cast<int>(std::max<std::int64_t>(0, left.count()));
#ifdef _WIN32
        const int result = ::WSAPoll(&pfd, 1, millis);
#else
        const int result = ::poll(&pfd, 1, millis);
#endif
        if (result > 0) return (pfd.revents & (events | POLLERR | POLLHUP)) != 0;
        if (result == 0 || left.count() <= 0 || !interrupted(socket_error())) return false;
    }
}

using Addresses = std::unique_ptr<addrinfo, decltype(&::freeaddrinfo)>;

Addresses resolve(const MtlsEndpoint& endpoint, bool server) {
    addrinfo hints{};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_protocol = IPPROTO_TCP;
    hints.ai_flags = (server ? AI_PASSIVE : 0) | AI_NUMERICSERV;
    addrinfo* result = nullptr;
    const auto service = std::to_string(endpoint.port);
    if (endpoint.host.find('\0') == std::string::npos && (server || (!endpoint.host.empty() && endpoint.port))) {
        ::getaddrinfo(endpoint.host.empty() ? nullptr : endpoint.host.c_str(), service.c_str(),
                      &hints, &result);
    }
    return {result, ::freeaddrinfo};
}

Socket tcp_connect(const MtlsEndpoint& endpoint, Deadline deadline) {
    const auto addresses = resolve(endpoint, false);
    for (auto* addr = addresses.get(); addr && Clock::now() < deadline; addr = addr->ai_next) {
        Socket socket(::socket(addr->ai_family, addr->ai_socktype, addr->ai_protocol));
        if (!socket || !prepare_socket(socket.fd)) continue;
        if (::connect(socket.fd, addr->ai_addr, static_cast<AddressSize>(addr->ai_addrlen)) == 0) return socket;
        if (!connecting(socket_error()) || !wait_socket(socket.fd, POLLOUT, deadline)) continue;

        int error = 0;
        AddressSize size = sizeof(error);
        if (::getsockopt(socket.fd, SOL_SOCKET, SO_ERROR, reinterpret_cast<char*>(&error), &size) == 0 &&
            error == 0) return socket;
    }
    return Socket{};
}

Socket tcp_listen(const MtlsEndpoint& endpoint) {
    const auto addresses = resolve(endpoint, true);
    for (auto* addr = addresses.get(); addr; addr = addr->ai_next) {
        Socket socket(::socket(addr->ai_family, addr->ai_socktype, addr->ai_protocol));
        if (!socket || !prepare_socket(socket.fd)) continue;
#ifdef _WIN32
        const int reuse_option = SO_EXCLUSIVEADDRUSE;
#else
        const int reuse_option = SO_REUSEADDR;
#endif
        const int enabled = 1;
        if (::setsockopt(socket.fd, SOL_SOCKET, reuse_option,
                         reinterpret_cast<const char*>(&enabled), sizeof(enabled)) == 0 &&
            ::bind(socket.fd, addr->ai_addr, static_cast<AddressSize>(addr->ai_addrlen)) == 0 &&
            ::listen(socket.fd, SOMAXCONN) == 0) return socket;
    }
    throw std::runtime_error("cannot bind mTLS listener");
}

// OpenSSL 3 ABI. The opaque types and macro values also keep OpenSSL headers
// out of the standalone daemon build, as in rt_tls_dyn.c.
struct SSL;
struct SSL_CTX;
struct SSL_METHOD;
struct X509;
struct X509_NAME;
struct X509_NAME_ENTRY;
struct ASN1_STRING;
struct X509_STORE_CTX;
struct X509_VERIFY_PARAM;
struct BIO;
struct BIO_METHOD;
struct OPENSSL_INIT_SETTINGS;

constexpr int tls13_version = 0x0304;
constexpr int verify_peer = 1;
constexpr int require_peer = 2;
constexpr int want_read = 2;
constexpr int want_write = 3;
constexpr int pem_file = 1;
constexpr int set_session_cache_mode = 44;
constexpr int set_sni = 55;
constexpr int set_min_protocol = 123;
constexpr unsigned no_partial_wildcards = 4;
constexpr int common_name_nid = 13;
constexpr int bio_source_sink = 0x0400;
constexpr int bio_flush = 11;
constexpr int bio_read_flag = 1;
constexpr int bio_write_flag = 2;
constexpr int bio_retry = 8;
constexpr int bio_retry_mask = 15;

#define SSL_SYMBOLS(X) \
    X(int, OPENSSL_init_ssl, (std::uint64_t, const OPENSSL_INIT_SETTINGS*)) \
    X(const SSL_METHOD*, TLS_client_method, ()) \
    X(const SSL_METHOD*, TLS_server_method, ()) \
    X(SSL_CTX*, SSL_CTX_new, (const SSL_METHOD*)) \
    X(void, SSL_CTX_free, (SSL_CTX*)) \
    X(long, SSL_CTX_ctrl, (SSL_CTX*, int, long, void*)) \
    X(void, SSL_CTX_set_verify, (SSL_CTX*, int, int (*)(int, X509_STORE_CTX*))) \
    X(int, SSL_CTX_set_num_tickets, (SSL_CTX*, std::size_t)) \
    X(void, SSL_CTX_set_default_passwd_cb, (SSL_CTX*, int (*)(char*, int, int, void*))) \
    X(int, SSL_CTX_use_certificate_chain_file, (SSL_CTX*, const char*)) \
    X(int, SSL_CTX_use_PrivateKey_file, (SSL_CTX*, const char*, int)) \
    X(int, SSL_CTX_check_private_key, (const SSL_CTX*)) \
    X(int, SSL_CTX_load_verify_file, (SSL_CTX*, const char*)) \
    X(SSL*, SSL_new, (SSL_CTX*)) \
    X(void, SSL_free, (SSL*)) \
    X(void, SSL_set_bio, (SSL*, BIO*, BIO*)) \
    X(long, SSL_ctrl, (SSL*, int, long, void*)) \
    X(X509_VERIFY_PARAM*, SSL_get0_param, (SSL*)) \
    X(long, SSL_get_verify_result, (const SSL*)) \
    X(X509*, SSL_get1_peer_certificate, (const SSL*)) \
    X(int, SSL_connect, (SSL*)) \
    X(int, SSL_accept, (SSL*)) \
    X(int, SSL_read_ex, (SSL*, void*, std::size_t, std::size_t*)) \
    X(int, SSL_write_ex, (SSL*, const void*, std::size_t, std::size_t*)) \
    X(int, SSL_get_error, (const SSL*, int))

#define CRYPTO_SYMBOLS(X) \
    X(unsigned int, OPENSSL_version_major, ()) \
    X(void, ERR_clear_error, ()) \
    X(void, CRYPTO_free, (void*, const char*, int)) \
    X(void, X509_free, (X509*)) \
    X(X509_NAME*, X509_get_subject_name, (const X509*)) \
    X(int, X509_NAME_get_index_by_NID, (const X509_NAME*, int, int)) \
    X(X509_NAME_ENTRY*, X509_NAME_get_entry, (const X509_NAME*, int)) \
    X(ASN1_STRING*, X509_NAME_ENTRY_get_data, (const X509_NAME_ENTRY*)) \
    X(int, ASN1_STRING_to_UTF8, (unsigned char**, const ASN1_STRING*)) \
    X(int, X509_VERIFY_PARAM_set1_host, (X509_VERIFY_PARAM*, const char*, std::size_t)) \
    X(int, X509_VERIFY_PARAM_set1_ip_asc, (X509_VERIFY_PARAM*, const char*)) \
    X(void, X509_VERIFY_PARAM_set_hostflags, (X509_VERIFY_PARAM*, unsigned int)) \
    X(int, BIO_get_new_index, ()) \
    X(BIO_METHOD*, BIO_meth_new, (int, const char*)) \
    X(void, BIO_meth_free, (BIO_METHOD*)) \
    X(int, BIO_meth_set_read, (BIO_METHOD*, int (*)(BIO*, char*, int))) \
    X(int, BIO_meth_set_write, (BIO_METHOD*, int (*)(BIO*, const char*, int))) \
    X(int, BIO_meth_set_ctrl, (BIO_METHOD*, long (*)(BIO*, int, long, void*))) \
    X(BIO*, BIO_new, (const BIO_METHOD*)) \
    X(void, BIO_set_init, (BIO*, int)) \
    X(void, BIO_set_data, (BIO*, void*)) \
    X(void*, BIO_get_data, (BIO*)) \
    X(void, BIO_clear_flags, (BIO*, int)) \
    X(void, BIO_set_flags, (BIO*, int))

struct OpenSsl {
#define DECLARE(result, name, args) result (*name) args = nullptr;
    SSL_SYMBOLS(DECLARE)
    CRYPTO_SYMBOLS(DECLARE)
#undef DECLARE
    BIO_METHOD* socket_method = nullptr;
};

const OpenSsl& tls();

template<class Char, class Operation>
int bio_transfer(BIO* bio, Char* data, int size, int retry_flag, Operation operation) {
    const auto& api = tls();
    api.BIO_clear_flags(bio, bio_retry_mask);
    if (!data || size <= 0) return 0;
    const auto fd = *static_cast<const SocketHandle*>(api.BIO_get_data(bio));
    for (;;) {
        const auto count = operation(fd, data, size);
        if (count >= 0) return static_cast<int>(count);
        const auto error = socket_error();
        if (interrupted(error)) continue;
        if (would_block(error)) api.BIO_set_flags(bio, retry_flag | bio_retry);
        return -1;
    }
}

// A socket BIO preserves Winsock's full SOCKET width and avoids SIGPIPE.
int bio_receive(BIO* bio, char* data, int size) {
    return bio_transfer(bio, data, size, bio_read_flag, [](SocketHandle fd, char* buf, int count) {
        return ::recv(fd, buf, count, 0);
    });
}
int bio_send(BIO* bio, const char* data, int size) {
    return bio_transfer(bio, data, size, bio_write_flag, [](SocketHandle fd, const char* buf, int count) {
#ifdef MSG_NOSIGNAL
        return ::send(fd, buf, count, MSG_NOSIGNAL);
#else
        return ::send(fd, buf, count, 0);
#endif
    });
}
long bio_control(BIO*, int command, long, void*) { return command == bio_flush; }

template<class Function>
bool load_function(Module module, const char* name, Function& function) {
    const auto address = symbol(module, name);
    static_assert(sizeof(address) == sizeof(function));
    std::memcpy(&function, &address, sizeof(function));
    return function != nullptr;
}

OpenSsl load_pair(const std::filesystem::path& dir, const char* crypto, const char* ssl) {
    using Library = std::unique_ptr<std::remove_pointer_t<Module>, decltype(&unload_module)>;
    Library crypto_lib(load_module(dir / crypto), unload_module);
    if (!crypto_lib) return {};
    Library ssl_lib(load_module(dir / ssl), unload_module);
    if (!ssl_lib) return {};

    OpenSsl api;
#define LOAD_SSL(result, name, args) if (!load_function(ssl_lib.get(), #name, api.name)) return {};
#define LOAD_CRYPTO(result, name, args) if (!load_function(crypto_lib.get(), #name, api.name)) return {};
    SSL_SYMBOLS(LOAD_SSL)
    CRYPTO_SYMBOLS(LOAD_CRYPTO)
#undef LOAD_SSL
#undef LOAD_CRYPTO
    if (api.OPENSSL_version_major() != 3 || api.OPENSSL_init_ssl(0, nullptr) != 1) return {};
    const int index = api.BIO_get_new_index();
    if (index < 0) return {};
    api.socket_method = api.BIO_meth_new(index | bio_source_sink, "Keel Obs TCP socket");
    if (!api.socket_method) return {};
    if (!api.BIO_meth_set_read(api.socket_method, bio_receive) ||
        !api.BIO_meth_set_write(api.socket_method, bio_send) ||
        !api.BIO_meth_set_ctrl(api.socket_method, bio_control)) {
        api.BIO_meth_free(api.socket_method);
        return {};
    }
    // Keep providers and callbacks resident for OpenSSL's process lifetime.
    ssl_lib.release();
    crypto_lib.release();
    return api;
}
#undef SSL_SYMBOLS
#undef CRYPTO_SYMBOLS

const OpenSsl& tls() {
    static const OpenSsl api = [] {
#ifdef _WIN32
        wchar_t executable[MAX_PATH]{};
        const auto size = ::GetModuleFileNameW(nullptr, executable, MAX_PATH);
        const auto app = size && size < MAX_PATH ?
            std::filesystem::path(executable).parent_path() : std::filesystem::path{};
        wchar_t system_directory[MAX_PATH]{};
        const auto system_size = ::GetSystemDirectoryW(system_directory, MAX_PATH);
        const auto system = system_size && system_size < MAX_PATH ?
            std::filesystem::path(system_directory) : std::filesystem::path{};
        const std::filesystem::path dirs[] = {app, system, "C:/Program Files/OpenSSL-Win64/bin",
                                             "C:/Program Files/OpenSSL-Win32/bin"};
#if defined(_M_ARM64) || defined(__aarch64__)
        constexpr auto crypto = "libcrypto-3-arm64.dll";
        constexpr auto ssl = "libssl-3-arm64.dll";
#elif defined(_WIN64)
        constexpr auto crypto = "libcrypto-3-x64.dll";
        constexpr auto ssl = "libssl-3-x64.dll";
#else
        constexpr auto crypto = "libcrypto-3.dll";
        constexpr auto ssl = "libssl-3.dll";
#endif
#elif defined(__APPLE__)
        const std::filesystem::path dirs[] = {"/opt/homebrew/opt/openssl@3/lib",
            "/usr/local/opt/openssl@3/lib", "/opt/local/libexec/openssl3/lib", "/usr/local/lib", ""};
        constexpr auto crypto = "libcrypto.3.dylib";
        constexpr auto ssl = "libssl.3.dylib";
#else
        const std::filesystem::path dirs[] = {""};
        constexpr auto crypto = "libcrypto.so.3";
        constexpr auto ssl = "libssl.so.3";
#endif
        for (const auto& dir : dirs) {
#ifdef _WIN32
            if (dir.empty()) continue;
#endif
            auto candidate = load_pair(dir, crypto, ssl);
            if (candidate.socket_method) return candidate;
#ifdef _WIN32
            candidate = load_pair(dir, "libcrypto-3.dll", "libssl-3.dll");
            if (candidate.socket_method) return candidate;
#endif
        }
        return OpenSsl{};
    }();
    return api;
}

using Context = std::unique_ptr<SSL_CTX, decltype(OpenSsl::SSL_CTX_free)>;

Context make_context(const MtlsCredentials& files, bool server) {
    const auto& api = tls();
    if (!api.socket_method || !sockets_ready()) throw std::runtime_error("OpenSSL 3 or TCP unavailable");

    const bool has_cert = !files.cert.empty();
    if (files.ca.empty() || (server && !has_cert) || has_cert != !files.key.empty() ||
        files.ca.find('\0') != std::string::npos || files.cert.find('\0') != std::string::npos ||
        files.key.find('\0') != std::string::npos) throw std::runtime_error("invalid mTLS credentials");

    api.ERR_clear_error();
    Context context(api.SSL_CTX_new(server ? api.TLS_server_method() : api.TLS_client_method()),
                    api.SSL_CTX_free);
    if (!context || api.SSL_CTX_ctrl(context.get(), set_min_protocol, tls13_version, nullptr) != 1 ||
        api.SSL_CTX_load_verify_file(context.get(), files.ca.c_str()) != 1) {
        throw std::runtime_error("cannot configure TLS 1.3 or load the mTLS CA");
    }

    api.SSL_CTX_set_verify(context.get(), verify_peer | (server ? require_peer : 0), nullptr);
    api.SSL_CTX_ctrl(context.get(), set_session_cache_mode, 0, nullptr);
    if (server && api.SSL_CTX_set_num_tickets(context.get(), 0) != 1) {
        throw std::runtime_error("cannot disable mTLS session tickets");
    }
    api.SSL_CTX_set_default_passwd_cb(context.get(), [](char*, int, int, void*) { return 0; });
    if (has_cert && (api.SSL_CTX_use_certificate_chain_file(context.get(), files.cert.c_str()) != 1 ||
                     api.SSL_CTX_use_PrivateKey_file(context.get(), files.key.c_str(), pem_file) != 1 ||
                     api.SSL_CTX_check_private_key(context.get()) != 1)) {
        throw std::runtime_error("cannot load the mTLS certificate and private key");
    }
    return context;
}

bool verify_hostname(SSL* ssl, const std::string& host) {
    const auto& api = tls();
    auto* params = api.SSL_get0_param(ssl);
    unsigned char address[16];
    if (::inet_pton(AF_INET, host.c_str(), address) == 1 ||
        ::inet_pton(AF_INET6, host.c_str(), address) == 1) {
        return api.X509_VERIFY_PARAM_set1_ip_asc(params, host.c_str()) == 1;
    }
    api.X509_VERIFY_PARAM_set_hostflags(params, no_partial_wildcards);
    return api.X509_VERIFY_PARAM_set1_host(params, host.c_str(), host.size()) == 1 &&
           api.SSL_ctrl(ssl, set_sni, 0, const_cast<char*>(host.c_str())) == 1;
}

class Stream {
public:
    Stream(SSL_CTX* context, Socket socket) : socket_(std::move(socket)),
        ssl_(tls().SSL_new(context), tls().SSL_free) {
        const auto& api = tls();
        if (auto* bio = ssl_ ? api.BIO_new(api.socket_method) : nullptr) {
            api.BIO_set_data(bio, &socket_.fd);
            api.BIO_set_init(bio, 1);
            api.SSL_set_bio(ssl_.get(), bio, bio);
        } else {
            ssl_.reset();
        }
    }

    bool handshake(const std::string* host, Deadline deadline) {
        const auto& api = tls();
        if (!ssl_ || (host && !verify_hostname(ssl_.get(), *host))) return false;
        return run(host ? api.SSL_connect : api.SSL_accept, deadline) &&
               api.SSL_get_verify_result(ssl_.get()) == 0;
    }

    std::optional<std::string> peer_cn() const {
        const auto& api = tls();
        const std::unique_ptr<X509, decltype(api.X509_free)> cert(
            api.SSL_get1_peer_certificate(ssl_.get()), api.X509_free);
        if (!cert) return std::nullopt;
        const auto* subject = api.X509_get_subject_name(cert.get());
        if (!subject) return std::nullopt;
        const int index = api.X509_NAME_get_index_by_NID(subject, common_name_nid, -1);
        if (index < 0 || api.X509_NAME_get_index_by_NID(subject, common_name_nid, index) >= 0) {
            return std::nullopt;
        }
        const auto* entry = api.X509_NAME_get_entry(subject, index);
        const auto* value = entry ? api.X509_NAME_ENTRY_get_data(entry) : nullptr;
        if (!value) return std::nullopt;
        unsigned char* utf8 = nullptr;
        const int length = api.ASN1_STRING_to_UTF8(&utf8, value);
        const auto free_utf8 = [&api](unsigned char* text) { api.CRYPTO_free(text, nullptr, 0); };
        const std::unique_ptr<unsigned char, decltype(free_utf8)> text(utf8, free_utf8);
        if (length <= 0 || length > 256 || !text || std::memchr(text.get(), 0, length)) return std::nullopt;
        return std::string(reinterpret_cast<const char*>(text.get()), static_cast<std::size_t>(length));
    }

    bool send(Bytes bytes, Deadline deadline) {
        return transfer(bytes, tls().SSL_write_ex, deadline);
    }

    std::optional<std::size_t> receive(Buffer bytes, Deadline deadline) {
        if (bytes.size() < header_size || !transfer(bytes.first(header_size), tls().SSL_read_ex, deadline)) {
            return std::nullopt;
        }
        std::uint32_t size = 0;
        for (std::size_t i = 0; i < sizeof(size); ++i) {
            size |= std::to_integer<std::uint32_t>(bytes[8 + i]) << (8 * i);
        }
        if (size > max_payload || size > bytes.size() - header_size ||
            !transfer(bytes.subspan(header_size, size), tls().SSL_read_ex, deadline)) return std::nullopt;
        return header_size + size;
    }

private:
    template<class Operation>
    bool run(Operation operation, Deadline deadline) {
        const auto& api = tls();
        while (Clock::now() < deadline) {
            api.ERR_clear_error();
            const int result = operation(ssl_.get());
            if (result == 1) return true;
            const int error = api.SSL_get_error(ssl_.get(), result);
            const short events = error == want_read ? POLLIN : error == want_write ? POLLOUT : 0;
            if (!events || !wait_socket(socket_.fd, events, deadline)) return false;
        }
        return false;
    }

    template<class Byte, class Operation>
    bool transfer(std::span<Byte> bytes, Operation operation, Deadline deadline) {
        while (!bytes.empty()) {
            std::size_t count = 0;
            if (!run([&](SSL* ssl) { return operation(ssl, bytes.data(), bytes.size(), &count); }, deadline) ||
                count == 0) return false;
            bytes = bytes.subspan(count);
        }
        return true;
    }

    Socket socket_;
    std::unique_ptr<SSL, decltype(OpenSsl::SSL_free)> ssl_;
};

std::uint64_t client_monotonic_ns() {
#ifdef _WIN32
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now().time_since_epoch()).count();
#else
    timespec now{};
    if (::clock_gettime(CLOCK_MONOTONIC, &now) != 0) return 0;
    return static_cast<std::uint64_t>(now.tv_sec) * 1'000'000'000 + static_cast<std::uint64_t>(now.tv_nsec);
#endif
}

} // namespace

struct MtlsClientTransport::Impl {
    MtlsEndpoint endpoint;
    std::string instance;
    std::chrono::milliseconds timeout;
    Context context;

    Impl(MtlsEndpoint address, const MtlsCredentials& credentials, std::string id,
         std::chrono::milliseconds limit)
        : endpoint(std::move(address)), instance(std::move(id)), timeout(limit),
          context(make_context(credentials, false)) {
        if (instance.size() > 255 || instance.find_first_of("/\\") != std::string::npos ||
            instance.find('\0') != std::string::npos || instance == "." || instance == ".." ||
            timeout <= std::chrono::milliseconds::zero()) {
            throw std::runtime_error("invalid mTLS instance or timeout");
        }
    }
};

MtlsClientTransport::MtlsClientTransport(MtlsEndpoint endpoint, MtlsCredentials credentials,
                                         std::string instance_id, std::chrono::milliseconds timeout)
    : impl_(std::make_unique<Impl>(std::move(endpoint), credentials, std::move(instance_id), timeout)) {}
MtlsClientTransport::~MtlsClientTransport() = default;

std::optional<std::size_t> MtlsClientTransport::exchange(Bytes request, Buffer response) {
    const auto frame = decode_frame(request);
    if (!frame || frame->status != Status::ok || response.size() < header_size) return std::nullopt;

    const auto& self = *impl_;
    std::vector<std::byte> routed;
    if (frame->flags == 0 && !self.instance.empty()) {
        const auto prefix = 1 + self.instance.size();
        if (frame->payload.size() > max_payload - prefix) return std::nullopt;
        routed.resize(header_size + prefix + frame->payload.size());
        auto payload = Buffer(routed).subspan(header_size);
        payload[0] = static_cast<std::byte>(self.instance.size());
        std::memcpy(payload.data() + 1, self.instance.data(), self.instance.size());
        std::copy(frame->payload.begin(), frame->payload.end(), payload.begin() + prefix);
        if (!encode_frame({frame->opcode, obsd_instance_route, frame->request_id,
                           frame->status, payload}, routed)) return std::nullopt;
        request = routed;
    }

    const auto deadline = deadline_after(self.timeout);
    const auto sent_ns = client_monotonic_ns();
    auto socket = tcp_connect(self.endpoint, deadline);
    if (!socket) return std::nullopt;
    Stream stream(self.context.get(), std::move(socket));
    if (!stream.handshake(&self.endpoint.host, deadline) || !stream.send(request, deadline)) {
        return std::nullopt;
    }
    const auto count = stream.receive(response, deadline);
    if (!count) return std::nullopt;
    const auto reply = decode_frame(response.first(*count));
    if (!reply || reply->opcode != frame->opcode || reply->request_id != frame->request_id) return std::nullopt;
    if (reply->flags == 0) return count;
    const auto admission = reply->flags & ~obsd_lease_duration;
    if (!(reply->flags & obsd_lease_duration) ||
        (admission != KEEL_OBS_WIRE_LEASE_FRESH && admission != KEEL_OBS_WIRE_LEASE_REPLAYED) ||
        reply->opcode != Opcode::open_lease ||
        reply->status != Status::ok || reply->payload.size() != 16 || !sent_ns) return std::nullopt;

    // Base the translated expiry on an instant before the server measured
    // remaining time, so network delay can only shorten a client's lease.
    auto expiry = response.subspan(header_size + 8, 8);
    std::uint64_t remaining = 0;
    for (std::size_t i = 0; i < expiry.size(); ++i) {
        remaining |= std::to_integer<std::uint64_t>(expiry[i]) << (8 * i);
    }
    const auto expires = sent_ns + std::min(remaining, UINT64_MAX - sent_ns);
    for (std::size_t i = 0; i < expiry.size(); ++i) {
        expiry[i] = static_cast<std::byte>((expires >> (8 * i)) & 0xff);
    }
    return encode_frame({reply->opcode, admission, reply->request_id, reply->status, reply->payload}, response);
}

struct MtlsServerListener::Impl {
    Context context;
    Socket socket;
    std::chrono::milliseconds timeout;

    Impl(const MtlsEndpoint& endpoint, const MtlsCredentials& credentials, std::chrono::milliseconds limit)
        : context(make_context(credentials, true)), socket(tcp_listen(endpoint)), timeout(limit) {
        if (timeout <= std::chrono::milliseconds::zero()) throw std::runtime_error("invalid mTLS timeout");
    }
};

MtlsServerListener::MtlsServerListener(MtlsEndpoint endpoint, MtlsCredentials credentials,
                                       std::chrono::milliseconds timeout)
    : impl_(std::make_unique<Impl>(endpoint, credentials, timeout)) {}
MtlsServerListener::~MtlsServerListener() = default;

std::uint16_t MtlsServerListener::port() const {
    sockaddr_storage address{};
    AddressSize size = sizeof(address);
    if (::getsockname(impl_->socket.fd, reinterpret_cast<sockaddr*>(&address), &size) != 0) {
        throw std::runtime_error("cannot read mTLS bound port");
    }
    if (address.ss_family == AF_INET6) return ntohs(reinterpret_cast<sockaddr_in6*>(&address)->sin6_port);
    return ntohs(reinterpret_cast<sockaddr_in*>(&address)->sin_port);
}

MtlsServerListener::Result MtlsServerListener::serve_once(std::chrono::milliseconds accept_timeout,
                                                         const Handler& handler) {
    auto& self = *impl_;
    if (!wait_socket(self.socket.fd, POLLIN, deadline_after(accept_timeout))) return Result::idle;
    Socket socket(::accept(self.socket.fd, nullptr, nullptr));
    if (!socket) {
        const auto error = socket_error();
        return would_block(error) || interrupted(error) ? Result::idle : Result::io_error;
    }
    if (!prepare_socket(socket.fd)) return Result::io_error;

    Stream stream(self.context.get(), std::move(socket));
    const auto deadline = deadline_after(self.timeout);
    if (!stream.handshake(nullptr, deadline)) return Result::rejected;
    const auto cn = stream.peer_cn();
    if (!cn) return Result::rejected;

    std::array<std::byte, max_frame> request;
    const auto count = stream.receive(request, deadline);
    if (!count) return Result::io_error;
    const auto frame = decode_frame(Bytes(request).first(*count));
    if (!frame || frame->status != Status::ok) return Result::io_error;

    std::array<std::byte, max_frame> response;
    const auto size = handler(*cn, *frame, response);
    if (!size || *size > response.size()) return Result::io_error;
    const auto reply = decode_frame(Bytes(response).first(*size));
    if (!reply || reply->opcode != frame->opcode || reply->request_id != frame->request_id ||
        !stream.send(Bytes(response).first(*size), deadline_after(self.timeout))) return Result::io_error;
    return Result::served;
}

} // namespace keel::obs
