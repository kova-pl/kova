#include "keel/obs/obs_client.hpp"

#include <algorithm>
#include <climits>
#include <cstring>
#include <utility>

#ifndef _WIN32
#include <cerrno>
#include <fcntl.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#endif

namespace keel::obs {
namespace {

using Bytes = std::span<const std::byte>;
using MutableBytes = std::span<std::byte>;

template<class T>
T load_le(Bytes bytes, std::size_t offset) {
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < sizeof(T); ++i) {
        value |= std::to_integer<std::uint64_t>(bytes[offset + i]) << (8 * i);
    }
    return static_cast<T>(value);
}

template<class T>
void store_le(MutableBytes bytes, std::size_t offset, T value) {
    for (std::size_t i = 0; i < sizeof(T); ++i) {
        bytes[offset + i] = static_cast<std::byte>((value >> (8 * i)) & 0xff);
    }
}

std::uint32_t frame_crc(Bytes bytes) {
    std::uint32_t crc = 0xffffffffu;
    for (std::size_t i = 0; i < bytes.size(); ++i) {
        crc ^= i >= 28 && i < header_size ? 0u : std::to_integer<std::uint32_t>(bytes[i]);
        for (int bit = 0; bit < 8; ++bit) {
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
        }
    }
    return ~crc;
}

bool valid_codes(std::uint16_t opcode, std::uint32_t status) {
    return opcode >= std::to_underlying(Opcode::get_manifest) &&
           opcode <= std::to_underlying(Opcode::poll_ring) &&
           status <= std::to_underlying(Status::breaker_open);
}

#ifndef _WIN32
using Clock = std::chrono::steady_clock;

struct Socket {
    int fd;
    ~Socket() { if (fd >= 0) ::close(fd); }
};

bool wait_socket(int fd, short events, Clock::time_point deadline) {
    for (;;) {
        auto left = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now());
        if (left.count() <= 0) return false;
        pollfd descriptor{fd, events, 0};
        int result = ::poll(&descriptor, 1, static_cast<int>(std::min<long long>(left.count(), INT_MAX)));
        if (result > 0) return (descriptor.revents & (events | POLLHUP)) != 0;
        if (result == 0 || errno != EINTR) return false;
    }
}

template<class Byte, class Transfer>
bool transfer(int fd, std::span<Byte> bytes, short events, Clock::time_point deadline,
              Transfer operation) {
    while (!bytes.empty()) {
        if (!wait_socket(fd, events, deadline)) return false;
        auto count = operation(fd, bytes.data(), bytes.size());
        if (count > 0) {
            bytes = bytes.subspan(static_cast<std::size_t>(count));
        } else if (count == 0 || (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK)) {
            return false;
        }
    }
    return true;
}
#endif

} // namespace

std::optional<std::size_t> encode_frame(const Frame& frame, MutableBytes out) {
    const auto opcode = std::to_underlying(frame.opcode);
    const auto status = std::to_underlying(frame.status);
    if (!valid_codes(opcode, status) || frame.payload.size() > max_payload ||
        out.size() < header_size + frame.payload.size()) return std::nullopt;
    out = out.first(header_size + frame.payload.size());
    if (!frame.payload.empty()) {
        std::memmove(out.data() + header_size, frame.payload.data(), frame.payload.size());
    }
    store_le(out, 0, wire_magic);
    store_le(out, 4, wire_version);
    store_le(out, 6, opcode);
    store_le(out, 8, static_cast<std::uint32_t>(frame.payload.size()));
    store_le(out, 12, frame.flags);
    store_le(out, 16, frame.request_id);
    store_le(out, 24, status);
    store_le(out, 28, frame_crc(out));
    return out.size();
}

std::optional<Frame> decode_frame(Bytes input) {
    if (input.size() < header_size || load_le<std::uint32_t>(input, 0) != wire_magic ||
        load_le<std::uint16_t>(input, 4) != wire_version) return std::nullopt;
    const auto opcode = load_le<std::uint16_t>(input, 6);
    const auto size = load_le<std::uint32_t>(input, 8);
    const auto status = load_le<std::uint32_t>(input, 24);
    if (!valid_codes(opcode, status) || size > max_payload || input.size() != header_size + size ||
        load_le<std::uint32_t>(input, 28) != frame_crc(input)) return std::nullopt;
    return Frame{static_cast<Opcode>(opcode), load_le<std::uint32_t>(input, 12),
                 load_le<std::uint64_t>(input, 16), static_cast<Status>(status),
                 input.subspan(header_size)};
}

UnixTransport::UnixTransport(std::string path, std::chrono::milliseconds timeout)
    : path_(std::move(path)), timeout_(timeout) {}

std::optional<std::size_t> UnixTransport::exchange(Bytes request, MutableBytes response) {
#ifdef _WIN32
    (void)request;
    (void)response;
    return std::nullopt;
#else
    sockaddr_un address{};
    if (path_.empty() || path_.size() >= sizeof(address.sun_path) ||
        path_.find('\0') != std::string::npos || response.size() < header_size ||
        timeout_ <= std::chrono::milliseconds::zero()) return std::nullopt;
    address.sun_family = AF_UNIX;
    std::memcpy(address.sun_path, path_.c_str(), path_.size() + 1);
    const auto length = static_cast<socklen_t>(offsetof(sockaddr_un, sun_path) + path_.size() + 1);
#ifdef __APPLE__
    address.sun_len = static_cast<unsigned char>(length);
#endif
    Socket socket{::socket(AF_UNIX, SOCK_STREAM, 0)};
    if (socket.fd < 0 || ::fcntl(socket.fd, F_SETFD, FD_CLOEXEC) < 0 ||
        ::fcntl(socket.fd, F_SETFL, O_NONBLOCK) < 0) return std::nullopt;
#ifdef SO_NOSIGPIPE
    const int enabled = 1;
    if (::setsockopt(socket.fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) < 0) {
        return std::nullopt;
    }
#endif
    const auto deadline = Clock::now() + std::min(timeout_, std::chrono::milliseconds(INT_MAX));
    if (::connect(socket.fd, reinterpret_cast<const sockaddr*>(&address), length) < 0) {
        if (errno != EINPROGRESS || !wait_socket(socket.fd, POLLOUT, deadline)) return std::nullopt;
        int error = 0;
        socklen_t error_size = sizeof(error);
        if (::getsockopt(socket.fd, SOL_SOCKET, SO_ERROR, &error, &error_size) < 0 || error) {
            return std::nullopt;
        }
    }
    auto send = [](int fd, const std::byte* data, std::size_t size) {
#ifdef MSG_NOSIGNAL
        return ::send(fd, data, size, MSG_NOSIGNAL);
#else
        return ::send(fd, data, size, 0);
#endif
    };
    auto receive = [](int fd, std::byte* data, std::size_t size) { return ::recv(fd, data, size, 0); };
    if (!transfer(socket.fd, request, POLLOUT, deadline, send) ||
        !transfer(socket.fd, response.first(header_size), POLLIN, deadline, receive)) {
        return std::nullopt;
    }
    const auto size = load_le<std::uint32_t>(response, 8);
    if (size > max_payload || size > response.size() - header_size ||
        !transfer(socket.fd, response.subspan(header_size, size), POLLIN, deadline, receive)) {
        return std::nullopt;
    }
    return header_size + size;
#endif
}

} // namespace keel::obs
