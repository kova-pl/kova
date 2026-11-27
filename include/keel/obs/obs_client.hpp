#pragma once

#include "keel/runtime/rt_coro.h"

#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <functional>
#include <memory>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>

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
    // The directory fd is borrowed. The validator runs on the connected
    // socket before any frame bytes are sent.
    UnixTransport(std::string basename, std::chrono::milliseconds timeout,
                  int directory_fd, std::function<bool(int)> validate_peer);

    std::optional<std::size_t> exchange(std::span<const std::byte> request,
                                        std::span<std::byte> response) override;
private:
    std::string path_;
    std::chrono::milliseconds timeout_;
    int directory_fd_ = -1;
    std::function<bool(int)> validate_peer_;
};

// Semantic event kinds use a reserved range. The runtime's ordinary anchor
// samples may use other kinds, which are eligible only as correlated evidence.
enum class EventKind : std::uint16_t {
    handoff = 0x100, scope_child, lock_acquire, lock_release, lock_wait_begin,
    lock_wait_end, io_submit, io_complete,
};

struct Event {
    std::uint64_t mono_ns;
    std::uint64_t entity_id;
    std::uint64_t request_tag;
    std::uint32_t generation;
    std::uint32_t site_id;
    std::uint32_t worker_id;
    std::uint16_t kind;
    std::uint16_t flags;
    // Handoff/scope: peer entity and generation. Lock: lock id, generation
    // and interval id. I/O: token id and generation. IDs are unsigned bits.
    std::uint64_t fields[3];
};

struct Shard {
    std::uint32_t worker_id;
    std::uint32_t epoch;
    std::uint64_t running_since_mono_ns;
    std::uint32_t last_site_id;
    bool in_systemstack;
    bool stale;
    bool missed_slots = false;
};

struct Evidence {
    std::string build_id;
    std::uint64_t start_mono_ns = 0;
    std::uint64_t end_mono_ns = 0;
    std::uint64_t dropped = 0;
    std::vector<Shard> shards;
    std::vector<keel_obs_entity_snap_t> entities;
    std::vector<Event> events;
};

// Evidence reply payload for Overview, DrillDown and CausalSlice. Encodes
// LE window start/end/dropped (u64), shard/entity/event counts and build ID
// length (u16), build ID bytes, 24-byte shards, 68-byte entities, 64-byte events.
// The authenticated request prefix is the raw 32-byte build ID followed by
// the 32-byte token. DrillDown adds lease u64, entity u64, generation u32.
// CausalSlice adds lease u64 and request tag u64.
std::optional<std::size_t> encode_evidence(const Evidence& evidence, std::span<std::byte> out);

struct Credentials {
    std::array<std::byte, 32> build_id;
    std::array<std::byte, 32> token;
};

struct PredicateInstruction {
    std::uint8_t op;
    std::uint8_t dst;
    std::uint8_t src0;
    std::uint8_t src1;
    std::uint32_t field_idx;
    std::int64_t imm;
};

struct LeasePlan {
    std::uint32_t site_id;
    std::span<const PredicateInstruction> instructions;
};

struct Response {
    Status status;
    // If even the admission envelope exceeds max_tokens, denial is returned
    // out of band with an empty JSON string.
    std::string json;
    std::size_t tokens_used = 0;
    std::string cursor;
    std::uint64_t lease_id = 0;
};

class Client {
public:
    // Transport must outlive the client. Evidence must identify the expected
    // build using the lowercase hex encoding of all 32 credential bytes.
    // Lease deadlines must be in the client's monotonic clock domain
    // (CLOCK_MONOTONIC on Unix, shared by both AF_UNIX endpoints).
    Client(Transport& transport, Credentials credentials, std::filesystem::path audit_path);
    ~Client();
    Client(const Client&) = delete;
    Client& operator=(const Client&) = delete;

    Response overview(std::size_t max_tokens);
    Response open_lease(LeasePlan plan, std::uint32_t ttl_ms,
                        std::span<const std::byte, 16> idempotency_key);
    Response close_lease(std::uint64_t lease_id);
    Response drill_down(std::uint64_t lease_id, std::uint64_t entity_id,
                        std::uint32_t generation, std::size_t max_tokens);
    // The first call fixes the cumulative budget for this lease and tag.
    // Each cursor is single use and belongs to the original evidence window.
    Response causal_slice(std::uint64_t lease_id, std::uint64_t request_tag,
                          std::size_t max_tokens, std::string_view cursor = {});

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace keel::obs
