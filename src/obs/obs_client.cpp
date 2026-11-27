#include "keel/obs/obs_client.hpp"

#include <algorithm>
#include <array>
#include <climits>
#include <cstring>
#include <limits>
#include <map>
#include <mutex>
#include <random>
#include <tuple>
#include <sys/stat.h>
#include <utility>

#include <bit>
#include <cerrno>
#include <fcntl.h>
#ifdef _WIN32
#include <io.h>
#else
#include <poll.h>
#include <sys/socket.h>
#include <sys/un.h>
#if !defined(__linux__)
#include <sys/wait.h>
#endif
#include <time.h>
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

#if !defined(__linux__)
int connect_relative(int socket, int directory, const sockaddr* address, socklen_t length) {
    // These systems have no /proc directory-fd paths. The child shares the
    // socket with the parent and changes only its own working directory.
    const auto child = ::fork();
    if (child < 0) return -1;
    if (child == 0) {
        if (::fchdir(directory) < 0) ::_exit(2);
        if (::connect(socket, address, length) == 0) ::_exit(0);
        ::_exit(errno == EINPROGRESS ? 1 : 2);
    }

    int status{};
    pid_t result;
    do {
        result = ::waitpid(child, &status, 0);
    } while (result < 0 && errno == EINTR);
    if (result == child && WIFEXITED(status)) {
        if (WEXITSTATUS(status) == 0) return 0;
        errno = WEXITSTATUS(status) == 1 ? EINPROGRESS : ECONNREFUSED;
    } else {
        errno = EIO;
    }
    return -1;
}
#endif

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

UnixTransport::UnixTransport(std::string basename, std::chrono::milliseconds timeout,
                             int directory_fd, std::function<bool(int)> validate_peer)
    : path_(std::move(basename)), timeout_(timeout), directory_fd_(directory_fd),
      validate_peer_(std::move(validate_peer)) {}

std::optional<std::size_t> UnixTransport::exchange(Bytes request, MutableBytes response) {
#ifdef _WIN32
    (void)request;
    (void)response;
    return std::nullopt;
#else
    if (path_.empty() || path_.find('\0') != std::string::npos || response.size() < header_size ||
        timeout_ <= std::chrono::milliseconds::zero()) return std::nullopt;
    if (directory_fd_ >= 0 && (path_.find('/') != path_.npos || path_ == "." || path_ == "..")) {
        return std::nullopt;
    }
#if defined(__linux__)
    const auto path = directory_fd_ < 0 ? path_ : "/proc/self/fd/" + std::to_string(directory_fd_) + '/' + path_;
#else
    const auto& path = path_;
#endif
    sockaddr_un address{};
    if (path.size() >= sizeof(address.sun_path)) return std::nullopt;
    address.sun_family = AF_UNIX;
    std::memcpy(address.sun_path, path.c_str(), path.size() + 1);
    const auto length = static_cast<socklen_t>(offsetof(sockaddr_un, sun_path) + path.size() + 1);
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
    const auto* endpoint = reinterpret_cast<const sockaddr*>(&address);
#if defined(__linux__)
    const auto connected = ::connect(socket.fd, endpoint, length);
#else
    const auto connected = directory_fd_ < 0 ? ::connect(socket.fd, endpoint, length) :
        connect_relative(socket.fd, directory_fd_, endpoint, length);
#endif
    if (connected < 0) {
        if (errno != EINPROGRESS || !wait_socket(socket.fd, POLLOUT, deadline)) return std::nullopt;
        int error = 0;
        socklen_t error_size = sizeof(error);
        if (::getsockopt(socket.fd, SOL_SOCKET, SO_ERROR, &error, &error_size) < 0 || error) {
            return std::nullopt;
        }
    }
    if (validate_peer_ && !validate_peer_(socket.fd)) return std::nullopt;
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

namespace {

struct MonoClock {
    using time_point = std::chrono::time_point<MonoClock, std::chrono::nanoseconds>;

    static time_point now() {
#ifdef _WIN32
        return time_point(std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now().time_since_epoch()));
#else
        // AF_UNIX peers share the stub's CLOCK_MONOTONIC epoch. In particular,
        // steady_clock can use CLOCK_MONOTONIC_RAW on Darwin.
        timespec ts{};
        if (::clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return time_point::max();
        return time_point(std::chrono::seconds(ts.tv_sec) + std::chrono::nanoseconds(ts.tv_nsec));
#endif
    }
};
constexpr std::size_t evidence_header_size = 32;
constexpr std::size_t shard_size = 24;
constexpr std::size_t entity_size = KEEL_OBS_ENTITY_WIRE_BYTES;
constexpr std::size_t event_size = 64;
constexpr std::size_t max_build_id = 128;
constexpr std::size_t lease_reply_budget = 2048;
constexpr std::size_t rows_per_page = 32;
constexpr std::size_t slices_per_lease = 64;
constexpr std::uint64_t correlation_ns = 1'000'000;

struct Reader {
    Bytes bytes;
    std::size_t offset = 0;

    template<class T>
    T get() {
        const auto value = load_le<T>(bytes, offset);
        offset += sizeof(T);
        return value;
    }
};

struct Writer {
    MutableBytes bytes;
    std::size_t offset = 0;

    template<class T>
    void put(T value) {
        store_le(bytes, offset, value);
        offset += sizeof(T);
    }
};

Event read_event(Reader& in) {
    Event event{};
    event.mono_ns = in.get<std::uint64_t>();
    event.entity_id = in.get<std::uint64_t>();
    event.request_tag = in.get<std::uint64_t>();
    event.generation = in.get<std::uint32_t>();
    event.site_id = in.get<std::uint32_t>();
    event.worker_id = in.get<std::uint32_t>();
    event.kind = in.get<std::uint16_t>();
    event.flags = in.get<std::uint16_t>();
    for (auto& field : event.fields) field = in.get<std::uint64_t>();
    return event;
}

bool valid_build_id(std::string_view id) {
    return !id.empty() && id.size() <= max_build_id &&
           std::all_of(id.begin(), id.end(), [](unsigned char ch) { return ch >= 32 && ch < 127; });
}

std::optional<Evidence> decode_evidence(Bytes bytes) {
    if (bytes.size() < evidence_header_size || bytes.size() > max_payload) return std::nullopt;
    Reader in{bytes};
    Evidence result;
    result.start_mono_ns = in.get<std::uint64_t>();
    result.end_mono_ns = in.get<std::uint64_t>();
    result.dropped = in.get<std::uint64_t>();
    const auto shards = in.get<std::uint16_t>();
    const auto entities = in.get<std::uint16_t>();
    const auto events = in.get<std::uint16_t>();
    const auto id_size = in.get<std::uint16_t>();
    if (bytes.size() != evidence_header_size + id_size + shards * shard_size +
                        entities * entity_size + events * event_size ||
        result.start_mono_ns > result.end_mono_ns) return std::nullopt;
    result.build_id.assign(reinterpret_cast<const char*>(bytes.data() + in.offset), id_size);
    if (!valid_build_id(result.build_id)) return std::nullopt;
    in.offset += id_size;
    result.shards.reserve(shards);
    result.entities.reserve(entities);
    result.events.reserve(events);
    for (std::size_t i = 0; i < shards; ++i) {
        Shard shard{};
        shard.worker_id = in.get<std::uint32_t>();
        shard.epoch = in.get<std::uint32_t>();
        shard.running_since_mono_ns = in.get<std::uint64_t>();
        shard.last_site_id = in.get<std::uint32_t>();
        const auto flags = in.get<std::uint32_t>();
        constexpr std::uint32_t valid_shard_flags = KEEL_OBS_SHARD_IN_SYSTEMSTACK |
            KEEL_OBS_SHARD_STALE | KEEL_OBS_SHARD_MISSED_SLOTS;
        if (flags & ~valid_shard_flags) return std::nullopt;
        shard.in_systemstack = (flags & KEEL_OBS_SHARD_IN_SYSTEMSTACK) != 0;
        shard.stale = (flags & KEEL_OBS_SHARD_STALE) != 0;
        shard.missed_slots = (flags & KEEL_OBS_SHARD_MISSED_SLOTS) != 0;
        result.shards.push_back(shard);
    }
    for (std::size_t i = 0; i < entities; ++i) {
        keel_obs_entity_snap_t entity{};
        entity.entity_id = in.get<std::uint64_t>();
        entity.since_mono_ns = in.get<std::uint64_t>();
        entity.wait_target_id = in.get<std::uint64_t>();
        entity.generation = in.get<std::uint32_t>();
        entity.wait_target_gen = in.get<std::uint32_t>();
        entity.last_site_id = in.get<std::uint32_t>();
        entity.entity_kind = in.get<std::uint16_t>();
        entity.wait_kind = in.get<std::uint16_t>();
        entity.worker_id = in.get<std::uint32_t>();
        entity.epoch = in.get<std::uint32_t>();
        entity.async_depth = in.get<std::uint32_t>();
        for (auto& site : entity.async_sites) site = in.get<std::uint32_t>();
        if (!entity.entity_id || !entity.generation || entity.async_depth > KEEL_OBS_ASYNC_SITES) {
            return std::nullopt;
        }
        result.entities.push_back(entity);
    }
    for (std::size_t i = 0; i < events; ++i) {
        auto event = read_event(in);
        if (event.mono_ns < result.start_mono_ns || event.mono_ns > result.end_mono_ns) {
            return std::nullopt;
        }
        result.events.push_back(event);
    }
    return result;
}

std::string quote(std::string_view value) {
    constexpr char hex[] = "0123456789abcdef";
    std::string out = "\"";
    for (unsigned char ch : value) {
        if (ch == '"' || ch == '\\') out += '\\';
        if (ch < 32 || ch >= 127) {
            out += "\\u00";
            out += hex[ch >> 4];
            out += hex[ch & 15];
        } else {
            out += static_cast<char>(ch);
        }
    }
    out += '"';
    return out;
}

std::string_view status_name(Status status) {
    switch (status) {
        case Status::ok: return "ok";
        case Status::partial: return "partial";
        case Status::unavailable: return "unavailable";
        case Status::denied: return "denied";
        case Status::expired: return "expired";
        case Status::bad_request: return "bad_request";
        case Status::breaker_open: return "breaker_open";
    }
    return "unavailable";
}

std::string array(std::span<const std::string> items) {
    std::string out = "[";
    for (const auto& item : items) {
        if (out.size() > 1) out += ',';
        out += item;
    }
    out += ']';
    return out;
}

struct Envelope {
    std::string_view build_id;
    Status status;
    const Evidence* evidence = nullptr;
    std::string_view missing;
    std::uint32_t ttl_ms = 0;
    std::string_view breaker_state = "unknown";
    std::uint64_t lease_id = 0;
};

Response render(const Envelope& envelope, std::string_view data, std::string_view cursor = {},
                bool omitted = false) {
    auto status = envelope.status;
    const auto* evidence = envelope.evidence;
    std::vector<std::string> shards;
    std::vector<std::string> missing;
    if (!envelope.missing.empty()) missing.push_back(quote(envelope.missing));
    if (omitted) missing.emplace_back("\"token_budget\"");
    if (evidence) {
        for (const auto& shard : evidence->shards) {
            shards.push_back("{\"worker\":" + std::to_string(shard.worker_id) +
                             ",\"epoch\":" + std::to_string(shard.epoch) +
                             ",\"status\":" + (shard.stale ? "\"stale\"" : "\"ok\"") +
                             ",\"running_since\":" + std::to_string(shard.running_since_mono_ns) +
                             ",\"last_site\":" + std::to_string(shard.last_site_id) +
                             ",\"in_systemstack\":" + (shard.in_systemstack ? "true}" : "false}"));
            if (shard.stale) missing.push_back(quote("worker:" + std::to_string(shard.worker_id)));
        }
        if (std::ranges::any_of(evidence->shards, &Shard::missed_slots)) {
            missing.emplace_back("\"scheduler_snapshot\"");
        }
        if (evidence->dropped) missing.emplace_back("\"ring_history\"");
    }
    if (status == Status::ok && !missing.empty()) status = Status::partial;
    const std::string prefix =
        "{\"schema_version\":1,\"build_id\":" + quote(envelope.build_id) +
        ",\"status\":" + quote(status_name(status)) +
        ",\"coverage\":{\"window\":{\"start_mono_ns\":" +
        std::to_string(evidence ? evidence->start_mono_ns : 0) +
        ",\"end_mono_ns\":" + std::to_string(evidence ? evidence->end_mono_ns : 0) +
        "},\"shard_epochs\":" + array(shards) +
        ",\"dropped\":" + std::to_string(evidence ? evidence->dropped : 0) +
        ",\"missing\":" + array(missing) + "},\"budget\":{\"tokenizer_id\":\"byte_bounded\",\"bytes_used\":";
    const std::string suffix =
        "},\"guardrails\":{\"ttl_remaining_ms\":" + std::to_string(envelope.ttl_ms) +
        ",\"breaker_state\":" + quote(envelope.breaker_state) + "},\"data\":" + std::string(data) +
        ",\"cursor\":" + (cursor.empty() ? "null" : quote(cursor)) + "}";
    // A byte is the unit of this conservative tokenizer. The length must
    // include the two self-referential decimal fields as well.
    constexpr std::string_view tokens_key = ",\"tokens_used\":";
    std::size_t length = prefix.size() + tokens_key.size() + suffix.size();
    for (;;) {
        std::string count = std::to_string(length);
        const auto next = prefix.size() + tokens_key.size() + suffix.size() + 2 * count.size();
        if (next == length) {
            return {status, prefix + count + std::string(tokens_key) + count + suffix,
                    length, std::string(cursor), envelope.lease_id};
        }
        length = next;
    }
}

Response denial(std::string_view build_id, std::size_t budget, std::string_view reason) {
    auto result = render({build_id, Status::denied, nullptr, reason}, "{}");
    if (result.tokens_used > budget) return {Status::denied, {}, 0, {}, 0};
    return result;
}

Response within_budget(Response result, std::string_view build_id, std::size_t budget) {
    if (result.tokens_used <= budget) return result;
    return denial(build_id, budget, "token_budget");
}

bool admits(std::string_view build_id, std::size_t budget) {
    return denial(build_id, budget, "token_budget").tokens_used != 0;
}

std::string entity_json(const keel_obs_entity_snap_t& entity, bool detail) {
    std::string out = "{\"entity_id\":" + std::to_string(entity.entity_id) +
                      ",\"generation\":" + std::to_string(entity.generation) +
                      ",\"worker\":" + std::to_string(entity.worker_id) +
                      ",\"wait_kind\":" + std::to_string(entity.wait_kind) +
                      ",\"since_mono_ns\":" + std::to_string(entity.since_mono_ns) +
                      ",\"last_site_id\":" + std::to_string(entity.last_site_id);
    if (detail) {
        std::vector<std::string> sites;
        for (std::size_t i = 0; i < entity.async_depth; ++i) {
            sites.push_back(std::to_string(entity.async_sites[i]));
        }
        out += ",\"entity_kind\":" + std::to_string(entity.entity_kind) +
               ",\"epoch\":" + std::to_string(entity.epoch) +
               ",\"wait_target_id\":" + std::to_string(entity.wait_target_id) +
               ",\"wait_target_gen\":" + std::to_string(entity.wait_target_gen) +
               ",\"async_sites\":" + array(sites);
    }
    return out + '}';
}

bool append_audit(const std::filesystem::path& path, const std::string& record) {
    if (path.empty()) return false;
#ifdef _WIN32
    const int fd = ::_wopen(path.c_str(), _O_WRONLY | _O_CREAT | _O_APPEND |
                                        _O_BINARY | _O_NOINHERIT, _S_IREAD | _S_IWRITE);
    if (fd < 0) return false;
    struct _stat info{};
    const bool written = ::_fstat(fd, &info) == 0 && (info.st_mode & _S_IFMT) == _S_IFREG &&
                         ::_write(fd, record.data(), static_cast<unsigned>(record.size())) ==
                             static_cast<int>(record.size()) &&
                         ::_commit(fd) == 0;
    return ::_close(fd) == 0 && written;
#else
    const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_APPEND |
                                       O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600);
    if (fd < 0) return false;
    struct stat info{};
    const bool written = ::fstat(fd, &info) == 0 && S_ISREG(info.st_mode) &&
                         ::write(fd, record.data(), record.size()) ==
                             static_cast<ssize_t>(record.size()) &&
                         ::fsync(fd) == 0;
    return ::close(fd) == 0 && written;
#endif
}

} // namespace

std::optional<std::size_t> encode_evidence(const Evidence& evidence, MutableBytes out) {
    if (!valid_build_id(evidence.build_id) || evidence.start_mono_ns > evidence.end_mono_ns ||
        evidence.shards.size() > max_payload / shard_size ||
        evidence.entities.size() > max_payload / entity_size ||
        evidence.events.size() > max_payload / event_size) return std::nullopt;
    const auto size = evidence_header_size + evidence.build_id.size() +
                      evidence.shards.size() * shard_size + evidence.entities.size() * entity_size +
                      evidence.events.size() * event_size;
    if (size > max_payload || size > out.size()) return std::nullopt;
    Writer writer{out};
    writer.put(evidence.start_mono_ns);
    writer.put(evidence.end_mono_ns);
    writer.put(evidence.dropped);
    writer.put(static_cast<std::uint16_t>(evidence.shards.size()));
    writer.put(static_cast<std::uint16_t>(evidence.entities.size()));
    writer.put(static_cast<std::uint16_t>(evidence.events.size()));
    writer.put(static_cast<std::uint16_t>(evidence.build_id.size()));
    std::memcpy(out.data() + writer.offset, evidence.build_id.data(), evidence.build_id.size());
    writer.offset += evidence.build_id.size();
    for (const auto& shard : evidence.shards) {
        writer.put(shard.worker_id);
        writer.put(shard.epoch);
        writer.put(shard.running_since_mono_ns);
        writer.put(shard.last_site_id);
        writer.put(static_cast<std::uint32_t>(
            (shard.in_systemstack ? KEEL_OBS_SHARD_IN_SYSTEMSTACK : 0u) |
            (shard.stale ? KEEL_OBS_SHARD_STALE : 0u) |
            (shard.missed_slots ? KEEL_OBS_SHARD_MISSED_SLOTS : 0u)));
    }
    for (const auto& entity : evidence.entities) {
        writer.put(entity.entity_id);
        writer.put(entity.since_mono_ns);
        writer.put(entity.wait_target_id);
        writer.put(entity.generation);
        writer.put(entity.wait_target_gen);
        writer.put(entity.last_site_id);
        writer.put(entity.entity_kind);
        writer.put(entity.wait_kind);
        writer.put(entity.worker_id);
        writer.put(entity.epoch);
        writer.put(entity.async_depth);
        for (auto site : entity.async_sites) writer.put(site);
    }
    for (const auto& event : evidence.events) {
        writer.put(event.mono_ns);
        writer.put(event.entity_id);
        writer.put(event.request_tag);
        writer.put(event.generation);
        writer.put(event.site_id);
        writer.put(event.worker_id);
        writer.put(event.kind);
        writer.put(event.flags);
        for (auto field : event.fields) writer.put(field);
    }
    return size;
}

namespace {

struct EventPair {
    std::optional<std::size_t> start;
    std::optional<std::size_t> end;
    bool ambiguous = false;

    void add(bool begins, std::size_t index) {
        auto& endpoint = begins ? start : end;
        if (endpoint) ambiguous = true;
        endpoint = index;
    }

    bool complete() const { return !ambiguous && start && end; }
};

using Identity = std::pair<std::uint64_t, std::uint32_t>;
using IntervalKey = std::tuple<Identity, Identity, std::uint64_t>; // resource, entity, interval
using Intervals = std::multimap<Identity, EventPair>;

std::string identity_json(Identity id) {
    return "{\"entity_id\":" + std::to_string(id.first) +
           ",\"generation\":" + std::to_string(id.second) + '}';
}

std::string event_json(const Event& event) {
    return "{\"entity_id\":" + std::to_string(event.entity_id) +
           ",\"generation\":" + std::to_string(event.generation) +
           ",\"mono_ns\":" + std::to_string(event.mono_ns) +
           ",\"site_id\":" + std::to_string(event.site_id) +
           ",\"worker\":" + std::to_string(event.worker_id) +
           ",\"event_kind\":" + std::to_string(event.kind) + '}';
}

struct Slice {
    Evidence evidence;
    std::vector<std::string> edges;
    std::vector<std::string> snapshots;
    std::vector<std::string> correlated;
    std::size_t offset = 0;
    std::size_t remaining = 0;
    std::string cursor;
    Status status = Status::ok;
    std::string_view missing;
};

void build_slice(Slice& slice, std::uint64_t tag) {
    for (const auto& entity : slice.evidence.entities) slice.snapshots.push_back(entity_json(entity, true));
    auto& events = slice.evidence.events;
    std::stable_sort(events.begin(), events.end(), [](const auto& a, const auto& b) {
        return a.mono_ns < b.mono_ns;
    });
    std::vector<bool> proved(events.size());
    std::vector<std::size_t> tagged;
    std::map<Identity, EventPair> io;
    std::map<IntervalKey, EventPair> holds;
    std::map<IntervalKey, EventPair> waits;
    for (std::size_t i = 0; i < events.size(); ++i) {
        const auto& event = events[i];
        if (event.request_tag == tag) tagged.push_back(i);
        if (!event.entity_id || !event.generation || !event.fields[0] ||
            !event.fields[1] || event.fields[1] > UINT32_MAX) continue;
        const Identity resource{event.fields[0], static_cast<std::uint32_t>(event.fields[1])};
        const Identity entity{event.entity_id, event.generation};
        const auto kind = static_cast<EventKind>(event.kind);
        switch (kind) {
            case EventKind::handoff:
            case EventKind::scope_child:
                if (event.request_tag != tag || resource == entity) break;
                slice.edges.push_back(std::string("{\"kind\":") +
                    (kind == EventKind::handoff ? "\"task_handoff\"" : "\"task_scope\"") +
                    ",\"from\":" + event_json(event) + ",\"to\":" + identity_json(resource) + '}');
                proved[i] = true;
                break;
            case EventKind::lock_acquire:
            case EventKind::lock_release:
                if (event.fields[2]) {
                    holds[{resource, entity, event.fields[2]}].add(kind == EventKind::lock_acquire, i);
                }
                break;
            case EventKind::lock_wait_begin:
            case EventKind::lock_wait_end:
                if (event.fields[2]) {
                    waits[{resource, entity, event.fields[2]}].add(kind == EventKind::lock_wait_begin, i);
                }
                break;
            case EventKind::io_submit:
            case EventKind::io_complete:
                io[resource].add(kind == EventKind::io_submit, i);
                break;
        }
    }

    for (const auto& [token, pair] : io) {
        if (!pair.complete()) continue;
        const auto& start = events[*pair.start];
        const auto& end = events[*pair.end];
        if (start.request_tag != tag || end.request_tag != tag || start.mono_ns > end.mono_ns) continue;
        slice.edges.push_back("{\"kind\":\"io_token_match\",\"token_id\":" +
            std::to_string(token.first) + ",\"token_generation\":" + std::to_string(token.second) +
            ",\"from\":" + event_json(start) + ",\"to\":" + event_json(end) + '}');
        proved[*pair.start] = proved[*pair.end] = true;
    }

    Intervals complete_holds;
    for (const auto& [key, pair] : holds) {
        if (pair.complete()) complete_holds.emplace(std::get<0>(key), pair);
    }
    for (const auto& [key, wait] : waits) {
        if (!wait.complete()) continue;
        const auto& start = events[*wait.start];
        const auto& end = events[*wait.end];
        if (start.request_tag != tag || end.request_tag != tag || start.mono_ns >= end.mono_ns) continue;
        const auto& lock = std::get<0>(key);
        const auto [first, last] = complete_holds.equal_range(lock);
        for (auto i = first; i != last; ++i) {
            const EventPair& hold = i->second;
            const auto& acquired = events[*hold.start];
            const auto& released = events[*hold.end];
            if (acquired.entity_id == start.entity_id && acquired.generation == start.generation) continue;
            const auto overlap_start = std::max(start.mono_ns, acquired.mono_ns);
            const auto overlap_end = std::min(end.mono_ns, released.mono_ns);
            if (overlap_start >= overlap_end) continue;
            if (slice.edges.size() == max_payload / event_size) {
                slice.status = Status::partial;
                slice.missing = "causal_edge_limit";
                return;
            }
            slice.edges.push_back("{\"kind\":\"lock_overlap\",\"lock_id\":" +
                std::to_string(lock.first) + ",\"lock_generation\":" + std::to_string(lock.second) +
                ",\"overlap_start_mono_ns\":" + std::to_string(overlap_start) +
                ",\"overlap_end_mono_ns\":" + std::to_string(overlap_end) +
                ",\"from\":" + event_json(acquired) + ",\"to\":" + event_json(start) + '}');
            proved[*hold.start] = proved[*hold.end] = proved[*wait.start] = proved[*wait.end] = true;
        }
    }

    for (std::size_t i = 0; i < events.size(); ++i) {
        if (proved[i]) continue;
        const auto time = events[i].mono_ns;
        const auto lower = time > correlation_ns ? time - correlation_ns : 0;
        auto first = std::lower_bound(tagged.begin(), tagged.end(), lower, [&](auto index, auto ns) {
            return events[index].mono_ns < ns;
        });
        if (first != tagged.end() && *first == i) ++first;
        if (first != tagged.end() &&
            events[*first].mono_ns - std::min(events[*first].mono_ns, time) <= correlation_ns) {
            slice.correlated.push_back(event_json(events[i]));
        }
    }
}

std::string slice_json(const Slice& slice, std::size_t offset, std::size_t count) {
    const auto edges = std::span(slice.edges);
    const auto snapshots = std::span(slice.snapshots);
    const auto samples = std::span(slice.correlated);
    const auto edge_start = std::min(offset, edges.size());
    const auto edge_end = std::min(offset + count, edges.size());
    const auto snapshot_start = std::min(offset - edge_start, snapshots.size());
    const auto snapshot_end = std::min(offset + count - edge_end, snapshots.size());
    const auto sample_start = offset - edge_start - snapshot_start;
    const auto sample_count = count - (edge_end - edge_start) - (snapshot_end - snapshot_start);
    return std::string("{\"history_gap\":") + (slice.evidence.dropped ? "true" : "false") +
           ",\"causal_edges\":" + array(edges.subspan(edge_start, edge_end - edge_start)) +
           (snapshots.empty() ? std::string{} : ",\"entities\":" + array(snapshots.subspan(snapshot_start, snapshot_end - snapshot_start))) +
           ",\"correlated\":" + array(samples.subspan(sample_start, sample_count)) + '}';
}

struct RemoteReply {
    Status status;
    Bytes payload;
    bool framed;
    bool fresh_admission = false;
};

struct Lease {
    MonoClock::time_point expires = MonoClock::time_point::max();
    bool closed = false;
    std::map<std::uint64_t, Slice> slices;
    std::optional<Slice> ring_capture;
};

std::string hex_bytes(Bytes bytes) {
    constexpr char hex[] = "0123456789abcdef";
    std::string output;
    output.reserve(2 * bytes.size());
    for (const auto byte : bytes) {
        const auto n = std::to_integer<unsigned char>(byte);
        output += hex[n >> 4];
        output += hex[n & 15];
    }
    return output;
}

constexpr std::size_t auth_size = 64;
constexpr std::size_t stub_overview_size = 24;
constexpr std::uint32_t ring_page_limit = 16;
constexpr std::uint32_t max_ring_pages = max_payload / (ring_page_limit * event_size);

} // namespace

struct Client::Impl {
    Transport& transport;
    Credentials credentials;
    std::string build_id;
    std::filesystem::path audit_path;
    std::mutex gate;
    std::array<std::byte, max_frame> receive;
    std::array<std::byte, max_frame> transmit;
    std::uint64_t request_id = 0;
    std::uint64_t cursor_id = 0;
    std::map<std::uint64_t, Lease> leases;

    Impl(Transport& value, Credentials auth, std::filesystem::path path)
        : transport(value), credentials(auth), build_id(hex_bytes(auth.build_id)),
          audit_path(std::move(path)) {}

    Writer authenticated(MutableBytes request) const {
        std::copy(credentials.build_id.begin(), credentials.build_id.end(), request.begin());
        std::copy(credentials.token.begin(), credentials.token.end(), request.begin() + 32);
        return {request, auth_size};
    }

    RemoteReply call(Opcode opcode, Bytes args) {
        const auto id = ++request_id;
        const auto size = encode_frame({opcode, 0, id, Status::ok, args}, transmit);
        if (!size) return {Status::bad_request, {}, false};
        const auto count = transport.exchange(Bytes(transmit).first(*size), receive);
        if (!count || *count > receive.size()) return {Status::unavailable, {}, false};
        auto response = decode_frame(Bytes(receive).first(*count));
        if (!response || response->opcode != opcode || response->request_id != id) {
            return {Status::unavailable, {}, false};
        }
        if (response->flags &&
            (opcode != Opcode::open_lease || response->status != Status::ok ||
             (response->flags != KEEL_OBS_WIRE_LEASE_FRESH &&
              response->flags != KEEL_OBS_WIRE_LEASE_REPLAYED))) return {Status::unavailable, {}, false};
        return {response->status, response->payload, true, response->flags == KEEL_OBS_WIRE_LEASE_FRESH};
    }

    std::optional<Evidence> evidence(RemoteReply reply) const {
        if (reply.status != Status::ok && reply.status != Status::partial) return std::nullopt;
        auto decoded = decode_evidence(reply.payload);
        if (!decoded || decoded->build_id != build_id) return std::nullopt;
        return decoded;
    }

    Response failure(Status status, std::size_t max_tokens, std::string_view missing) const {
        return within_budget(render({build_id, status, nullptr, missing}, "{}"), build_id, max_tokens);
    }

    Lease* find_lease(std::uint64_t id) {
        auto it = leases.find(id);
        return it == leases.end() ? nullptr : &it->second;
    }

    std::uint32_t remaining_ms(const Lease* lease) const {
        if (!lease || lease->expires == MonoClock::time_point::max()) return 0;
        const auto remaining = std::chrono::ceil<std::chrono::milliseconds>(lease->expires - MonoClock::now());
        return static_cast<std::uint32_t>(std::clamp<std::int64_t>(remaining.count(), 0, UINT32_MAX));
    }

    Response page(Slice& slice, std::uint64_t lease_id, std::uint32_t ttl,
                  std::size_t page_budget);
    std::optional<Slice> ring_slice(std::uint64_t lease_id, Status& status);

    std::string next_cursor() {
        // Cursor bindings live in the client. A nonce also prevents guessing
        // an issued cursor for a different query on this client.
        std::random_device random;
        std::array<std::byte, 16> nonce{};
        store_le(MutableBytes(nonce), 0, ++cursor_id);
        store_le(MutableBytes(nonce), 8, (std::uint64_t(random()) << 32) | random());
        return hex_bytes(nonce);
    }
};

namespace {

bool expired(const Lease* lease) {
    return lease && (lease->closed || MonoClock::now() >= lease->expires);
}

std::string_view breaker_name(std::uint32_t value) {
    constexpr std::string_view names[] = {"CLOSED", "DEGRADED", "OPEN", "HALF_OPEN"};
    return value < std::size(names) ? names[value] : "unknown";
}

Status invalid_evidence_status(Status status) {
    return status == Status::ok || status == Status::partial ? Status::unavailable : status;
}

std::string anomaly_json(const std::vector<keel_obs_entity_snap_t>& entities) {
    std::map<std::uint16_t, std::size_t> by_wait_kind;
    for (const auto& entity : entities) ++by_wait_kind[entity.wait_kind];
    std::vector<std::string> rows;
    for (const auto& [kind, count] : by_wait_kind) {
        rows.push_back("{\"wait_kind\":" + std::to_string(kind) +
                       ",\"count\":" + std::to_string(count) + '}');
    }
    return array(rows);
}

} // namespace

Client::Client(Transport& transport, Credentials credentials, std::filesystem::path audit_path)
    : impl_(std::make_unique<Impl>(transport, credentials, std::move(audit_path))) {}

Client::~Client() = default;

Response Client::overview(std::size_t max_tokens) {
    auto& self = *impl_;
    std::lock_guard lock(self.gate);
    if (!admits(self.build_id, max_tokens)) return denial(self.build_id, max_tokens, "token_budget");
    std::array<std::byte, auth_size> args;
    self.authenticated(args);
    const auto remote = self.call(Opcode::overview, args);
    if (remote.status == Status::ok && remote.payload.size() == stub_overview_size) {
        const auto breaker = load_le<std::uint32_t>(remote.payload, 16);
        const auto workers = load_le<std::uint32_t>(remote.payload, 20);
        auto result = render({self.build_id, Status::partial, nullptr, "scheduler_snapshot", 0,
                              breaker_name(breaker)},
                             "{\"worker_count\":" + std::to_string(workers) +
                             ",\"anomaly_distribution\":[],\"candidates\":[]}");
        return within_budget(std::move(result), self.build_id, max_tokens);
    }
    auto evidence = self.evidence(remote);
    if (!evidence) {
        return self.failure(invalid_evidence_status(remote.status), max_tokens, "overview");
    }
    const auto distribution = anomaly_json(evidence->entities);
    std::sort(evidence->entities.begin(), evidence->entities.end(), [](const auto& a, const auto& b) {
        const auto priority_a = a.wait_kind >= KEEL_OBS_WAIT_PARKED ? 0 : 1;
        const auto priority_b = b.wait_kind >= KEEL_OBS_WAIT_PARKED ? 0 : 1;
        return std::tie(priority_a, a.since_mono_ns, a.entity_id, a.generation) <
               std::tie(priority_b, b.since_mono_ns, b.entity_id, b.generation);
    });
    std::vector<std::string> candidates;
    const auto limit = std::min<std::size_t>(16, evidence->entities.size());
    for (auto& entity : std::span(evidence->entities).first(limit)) {
        candidates.push_back(entity_json(entity, false));
    }
    const Envelope envelope{self.build_id, remote.status, &*evidence, {}};
    for (;;) {
        auto response = render(envelope, "{\"anomaly_distribution\":" + distribution +
                               ",\"candidates\":" + array(candidates) + '}', {},
                               candidates.size() < limit);
        if (response.tokens_used <= max_tokens || candidates.empty()) {
            return within_budget(std::move(response), self.build_id, max_tokens);
        }
        candidates.pop_back();
    }
}

Response Client::open_lease(LeasePlan plan, std::uint32_t ttl_ms,
                           std::span<const std::byte, 16> idempotency_key) {
    auto& self = *impl_;
    std::lock_guard lock(self.gate);
    if (!ttl_ms || !plan.site_id || plan.instructions.empty() || plan.instructions.size() > 32) {
        return self.failure(Status::bad_request, lease_reply_budget, "lease_plan");
    }
    const auto ts = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();
    const auto record = "{\"schema_version\":1,\"action\":\"open_lease\",\"unix_ms\":" +
        std::to_string(ts) + ",\"build_id\":" + quote(self.build_id) +
        ",\"idempotency_key\":" + quote(hex_bytes(idempotency_key)) +
        ",\"ttl_ms\":" + std::to_string(ttl_ms) + ",\"site_id\":" + std::to_string(plan.site_id) +
        ",\"instruction_count\":" + std::to_string(plan.instructions.size()) + "}\n";
    if (!append_audit(self.audit_path, record)) {
        return denial(self.build_id, lease_reply_budget, "audit_log");
    }

    std::array<std::byte, auth_size + 32 + 32 * 16> args;
    auto writer = self.authenticated(args);
    for (auto byte : idempotency_key) writer.put(std::to_integer<std::uint8_t>(byte));
    writer.put(std::uint64_t(ttl_ms) * 1'000'000);
    writer.put(plan.site_id);
    writer.put(static_cast<std::uint32_t>(plan.instructions.size()));
    for (const auto& insn : plan.instructions) {
        writer.put(insn.op);
        writer.put(insn.dst);
        writer.put(insn.src0);
        writer.put(insn.src1);
        writer.put(insn.field_idx);
        writer.put(std::bit_cast<std::uint64_t>(insn.imm));
    }
    const auto sent = MonoClock::now();
    const auto remote = self.call(Opcode::open_lease, Bytes(args).first(writer.offset));
    if (remote.status != Status::ok || remote.payload.size() != 16 ||
        !load_le<std::uint64_t>(remote.payload, 0)) {
        return self.failure(remote.status == Status::ok ? Status::unavailable : remote.status,
                            lease_reply_budget, "lease");
    }
    const auto id = load_le<std::uint64_t>(remote.payload, 0);
    const auto server_expires = load_le<std::uint64_t>(remote.payload, 8);
    auto& lease = self.leases.try_emplace(id).first->second;
    constexpr auto max_deadline_ns = MonoClock::time_point::max().time_since_epoch().count() - 1;
    lease.expires = MonoClock::time_point(std::chrono::nanoseconds(
        std::min<std::uint64_t>(server_expires, max_deadline_ns)));
    if (lease.expires <= sent || expired(&lease)) {
        if (remote.fresh_admission) {
            std::array<std::byte, auth_size + 8> close_args;
            self.authenticated(close_args).put(id);
            self.call(Opcode::close_lease, close_args);
            lease.closed = true;
        }
        lease.slices.clear();
        lease.ring_capture.reset();
        return self.failure(Status::expired, lease_reply_budget, "lease");
    }
    return render({self.build_id, Status::ok, nullptr, {}, self.remaining_ms(&lease),
                   "unknown", id}, "{\"lease_id\":" + std::to_string(id) + "}");
}

Response Client::close_lease(std::uint64_t lease_id) {
    auto& self = *impl_;
    std::lock_guard lock(self.gate);
    if (!lease_id) return self.failure(Status::bad_request, lease_reply_budget, "lease");
    std::array<std::byte, auth_size + 8> args;
    auto writer = self.authenticated(args);
    writer.put(lease_id);
    const auto remote = self.call(Opcode::close_lease, args);
    if (remote.status == Status::ok && !remote.payload.empty()) {
        return self.failure(Status::unavailable, lease_reply_budget, "lease");
    }
    if (remote.status == Status::ok || remote.status == Status::expired) {
        if (auto* lease = self.find_lease(lease_id)) {
            lease->closed = true;
            lease->slices.clear();
            lease->ring_capture.reset();
        }
    }
    return render({self.build_id, remote.status, nullptr, {}}, "{}");
}

Response Client::drill_down(std::uint64_t lease_id, std::uint64_t entity_id,
                            std::uint32_t generation, std::size_t max_tokens) {
    auto& self = *impl_;
    std::lock_guard lock(self.gate);
    if (!admits(self.build_id, max_tokens)) return denial(self.build_id, max_tokens, "token_budget");
    if (!lease_id || !entity_id || !generation) {
        return self.failure(Status::bad_request, max_tokens, "entity_identity");
    }
    const Lease* lease = self.find_lease(lease_id);
    if (expired(lease)) return self.failure(Status::expired, max_tokens, "lease");
    std::array<std::byte, auth_size + 20> args;
    auto writer = self.authenticated(args);
    writer.put(lease_id);
    writer.put(entity_id);
    writer.put(generation);
    const auto remote = self.call(Opcode::drill_down, args);
    if (expired(lease)) return self.failure(Status::expired, max_tokens, "lease");
    auto evidence = self.evidence(remote);
    if (!evidence) {
        return self.failure(invalid_evidence_status(remote.status), max_tokens, "scheduler_snapshot");
    }
    if (evidence->entities.size() != 1 || evidence->entities.front().entity_id != entity_id ||
        evidence->entities.front().generation != generation) {
        return within_budget(render({self.build_id, Status::unavailable, &*evidence,
                                     "entity_generation", self.remaining_ms(lease)}, "{}"),
                             self.build_id, max_tokens);
    }
    const auto& entity = evidence->entities.front();
    const Envelope envelope{self.build_id, remote.status, &*evidence, {}, self.remaining_ms(lease)};
    auto response = render(envelope, "{\"entity\":" + entity_json(entity, true) + '}');
    if (response.tokens_used > max_tokens) {
        response = render(envelope, "{\"entity\":" + entity_json(entity, false) + '}', {}, true);
    }
    return within_budget(std::move(response), self.build_id, max_tokens);
}

std::optional<Slice> Client::Impl::ring_slice(std::uint64_t lease_id, Status& status) {
    std::array<std::byte, auth_size + 16> args;
    auto writer = authenticated(args);
    const auto overview = call(Opcode::overview, Bytes(args).first(auth_size));
    if (overview.status != Status::ok || overview.payload.size() != stub_overview_size) {
        status = invalid_evidence_status(overview.status);
        return std::nullopt;
    }
    const auto worker_count = load_le<std::uint32_t>(overview.payload, 20);
    writer.put(lease_id);
    Slice slice;
    slice.evidence.build_id = build_id;
    // The stub reports event history without a scheduler epoch or expected
    // time window. Report that coverage gap even on a fully drained ring.
    slice.status = Status::partial;
    slice.missing = "scheduler_snapshot";
    std::uint32_t pages = 0;
    bool accepted_page = false;
    for (std::uint32_t worker = 0; worker < worker_count && pages < max_ring_pages; ++worker) {
        store_le(MutableBytes(args), auth_size + 8, worker);
        store_le(MutableBytes(args), auth_size + 12, ring_page_limit);
        std::uint32_t dropped = 0;
        std::optional<Status> poll_error;
        do {
            ++pages;
            auto reply = call(Opcode::poll_ring, args);
            if (reply.status != Status::ok && reply.status != Status::partial) {
                poll_error = reply.status;
                break;
            }
            if (reply.payload.empty() && reply.status == Status::partial) break;
            if (reply.payload.size() < 8) {
                poll_error = Status::unavailable;
                break;
            }
            Reader reader{reply.payload};
            const auto count = reader.get<std::uint32_t>();
            const auto page_dropped = reader.get<std::uint32_t>();
            if (count > ring_page_limit || reply.payload.size() != 8 + count * event_size) {
                poll_error = Status::unavailable;
                break;
            }
            std::array<Event, ring_page_limit> records;
            auto page = std::span(records).first(count);
            for (auto& event : page) event = read_event(reader);
            if (std::any_of(page.begin(), page.end(), [worker](const auto& event) { return event.worker_id != worker; })) {
                poll_error = Status::unavailable;
                break;
            }
            slice.evidence.events.insert(slice.evidence.events.end(), page.begin(), page.end());
            dropped = std::max(dropped, page_dropped);
            accepted_page = true;
            if (reply.status == Status::ok || !count) break;
        } while (pages < max_ring_pages);
        slice.evidence.dropped += dropped;
        if (poll_error) {
            if (!accepted_page) {
                status = *poll_error;
                return std::nullopt;
            }
            // Validated pages have already advanced the runtime ring tail.
            slice.missing = "event_history";
            break;
        }
    }
    const auto [first, last] = std::minmax_element(
        slice.evidence.events.begin(), slice.evidence.events.end(),
        [](const auto& a, const auto& b) { return a.mono_ns < b.mono_ns; });
    if (first != slice.evidence.events.end()) {
        slice.evidence.start_mono_ns = first->mono_ns;
        slice.evidence.end_mono_ns = last->mono_ns;
    }
    return slice;
}

Response Client::Impl::page(Slice& slice, std::uint64_t lease_id, std::uint32_t ttl,
                            std::size_t page_budget) {
    const auto limit = std::min(page_budget, slice.remaining);
    const auto total = slice.edges.size() + slice.snapshots.size() + slice.correlated.size();
    const auto pending = total - slice.offset;
    const Envelope envelope{build_id, slice.status, &slice.evidence, slice.missing, ttl,
                            "unknown", lease_id};
    std::string cursor;
    std::optional<Response> terminal;
    std::size_t terminal_count = 0;
    for (auto count = std::min(rows_per_page, pending);; --count) {
        const auto data = slice_json(slice, slice.offset, count);
        if (ttl && count && count < pending) {
            if (cursor.empty()) cursor = next_cursor();
            auto paged = render(envelope, data, cursor);
            const auto next = render(envelope, slice_json(slice, slice.offset + count, 1), {},
                                     count + 1 < pending);
            if (paged.tokens_used <= limit && next.tokens_used <= slice.remaining - paged.tokens_used) {
                slice.offset += count;
                slice.remaining -= paged.tokens_used;
                slice.cursor = cursor;
                return paged;
            }
        }
        if (!terminal && (count == pending || slice.cursor.empty())) {
            auto result = render(envelope, data, {}, count < pending);
            if (result.tokens_used <= limit) {
                terminal = std::move(result);
                terminal_count = count;
                if (count == pending) break;
            }
        }
        if (!count) break;
    }
    if (terminal) {
        slice.offset += terminal_count;
        slice.remaining -= terminal->tokens_used;
        slice.cursor.clear();
        return std::move(*terminal);
    }
    // A valid continuation that cannot fit emits zero bytes and leaves the
    // cursor usable with the original remaining balance.
    if (!slice.cursor.empty()) return {Status::denied, {}, 0, {}, 0};
    return denial(build_id, limit, "token_budget");
}

Response Client::causal_slice(std::uint64_t lease_id, std::uint64_t request_tag,
                              std::size_t max_tokens, std::string_view cursor) {
    auto& self = *impl_;
    std::lock_guard lock(self.gate);
    if (!admits(self.build_id, max_tokens)) return denial(self.build_id, max_tokens, "token_budget");
    if (!lease_id || !request_tag) {
        return self.failure(Status::bad_request, max_tokens, "lease_or_tag");
    }
    Lease* lease = self.find_lease(lease_id);
    if (expired(lease)) return self.failure(Status::expired, max_tokens, "lease");
    if (lease) {
        auto it = lease->slices.find(request_tag);
        if (it != lease->slices.end()) {
            if (cursor.empty() || cursor != it->second.cursor) {
                return denial(self.build_id, max_tokens, "cursor");
            }
            return self.page(it->second, lease_id, self.remaining_ms(lease), max_tokens);
        }
        if (lease->slices.size() == slices_per_lease) return denial(self.build_id, max_tokens, "slice_limit");
    }
    if (!cursor.empty()) return denial(self.build_id, max_tokens, "cursor");

    Slice slice;
    std::optional<Slice> capture;
    if (lease && lease->ring_capture) {
        slice = *lease->ring_capture;
    } else {
        std::array<std::byte, auth_size + 16> args;
        auto writer = self.authenticated(args);
        writer.put(lease_id);
        writer.put(request_tag);
        const auto remote = self.call(Opcode::causal_slice, args);
        if (remote.framed && remote.status == Status::unavailable && remote.payload.empty()) {
            auto error = Status::unavailable;
            capture = self.ring_slice(lease_id, error);
            if (!capture) return self.failure(error, max_tokens, "event_history");
            slice = *capture;
        } else {
            auto evidence = self.evidence(remote);
            if (!evidence) {
                return self.failure(invalid_evidence_status(remote.status), max_tokens, "event_history");
            }
            slice.evidence = std::move(*evidence);
            slice.status = remote.status;
            if (remote.status == Status::partial && slice.evidence.events.empty()) slice.missing = "event_history";
        }
    }

    if (expired(lease)) return self.failure(Status::expired, max_tokens, "lease");
    slice.remaining = max_tokens;
    build_slice(slice, request_tag);
    auto response = self.page(slice, lease_id, self.remaining_ms(lease), max_tokens);
    if (response.status != Status::denied || capture) {
        if (!lease) lease = &self.leases.try_emplace(lease_id).first->second;
        if (capture) lease->ring_capture = std::move(capture);
        if (response.status != Status::denied) lease->slices.emplace(request_tag, std::move(slice));
    }
    return response;
}

} // namespace keel::obs
