#pragma once

#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <span>
#include <string>

namespace keel::obs {

inline constexpr std::uint32_t wire_magic = 0x53424f4b;
inline constexpr std::uint16_t wire_version = 1;
inline constexpr std::size_t header_size = 32;
inline constexpr std::size_t max_payload = 65536;
inline constexpr std::size_t max_frame = header_size + max_payload;

enum class Opcode : std::uint16_t {
    get_manifest = 1, overview, open_lease, drill_down, causal_slice, close_lease, poll_ring,
};

enum class Status : std::uint32_t {
    ok = 0, partial, unavailable, denied, expired, bad_request, breaker_open,
};

struct Frame {
    Opcode opcode;
    std::uint32_t flags;
    std::uint64_t request_id;
    Status status;
    std::span<const std::byte> payload;
};

std::optional<std::size_t> encode_frame(const Frame& frame, std::span<std::byte> out);
// The input owns the decoded payload. Parsing validates length, version, opcode,
// status, and CRC without allocating or reading outside the provided span.
std::optional<Frame> decode_frame(std::span<const std::byte> input);

class Transport {
public:
    virtual ~Transport() = default;
    // Send exactly one complete request and return exactly one complete response.
    // Implementations may authenticate an mTLS peer before exchanging frames.
    virtual std::optional<std::size_t> exchange(std::span<const std::byte> request,
                                                std::span<std::byte> response) = 0;
};

class UnixTransport final : public Transport {
public:
    explicit UnixTransport(std::string path,
                           std::chrono::milliseconds timeout = std::chrono::seconds(2));
    std::optional<std::size_t> exchange(std::span<const std::byte> request,
                                        std::span<std::byte> response) override;
private:
    std::string path_;
    std::chrono::milliseconds timeout_;
};

} // namespace keel::obs
