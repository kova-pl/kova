#include "keel/obs/obsd_server.hpp"

#include <algorithm>
#include <set>
#include <stdexcept>
#include <utility>

#ifndef _WIN32
#include <fcntl.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#endif

namespace keel::obs {
namespace {

using Bytes = std::span<const std::byte>;
using Buffer = std::span<std::byte>;
using Clock = std::chrono::steady_clock;
namespace fs = std::filesystem;

std::uint64_t read_u64(Bytes bytes) {
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < sizeof(value); ++i) {
        value |= std::to_integer<std::uint64_t>(bytes[i]) << (8 * i);
    }
    return value;
}

void write_u64(Buffer bytes, std::uint64_t value) {
    for (std::size_t i = 0; i < sizeof(value); ++i) {
        bytes[i] = static_cast<std::byte>((value >> (8 * i)) & 0xff);
    }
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

std::string_view opcode_name(Opcode opcode) {
    switch (opcode) {
    case Opcode::get_manifest: return "GetManifest";
    case Opcode::overview: return "Overview";
    case Opcode::open_lease: return "OpenLease";
    case Opcode::drill_down: return "DrillDown";
    case Opcode::causal_slice: return "CausalSlice";
    case Opcode::close_lease: return "CloseLease";
    case Opcode::poll_ring: return "PollRing";
    }
    return "Unknown";
}

std::string hex(Bytes bytes) {
    constexpr std::string_view digits = "0123456789abcdef";
    std::string result;
    result.reserve(2 * bytes.size());
    for (auto byte : bytes) {
        const auto value = std::to_integer<unsigned>(byte);
        result += digits[value >> 4];
        result += digits[value & 15];
    }
    return result;
}

std::size_t utf8_length(std::string_view input) {
    const auto first = static_cast<unsigned char>(input.front());
    if (first < 0x80) return 1;
    const auto length = first < 0xc2 ? 0u : first < 0xe0 ? 2u :
                        first < 0xf0 ? 3u : first <= 0xf4 ? 4u : 0u;
    if (!length || input.size() < length) return 0;
    const auto second = static_cast<unsigned char>(input[1]);
    if ((first == 0xe0 && second < 0xa0) || (first == 0xed && second >= 0xa0) ||
        (first == 0xf0 && second < 0x90) || (first == 0xf4 && second >= 0x90)) return 0;
    for (std::size_t i = 1; i < length; ++i) {
        if ((static_cast<unsigned char>(input[i]) & 0xc0) != 0x80) return 0;
    }
    return length;
}

bool valid_utf8(std::string_view value) {
    while (!value.empty()) {
        const auto length = utf8_length(value);
        if (!length) return false;
        value.remove_prefix(length);
    }
    return true;
}

// Preserve valid UTF-8 and escape invalid bytes in audit fields.
std::string quote(std::string_view value) {
    std::string result = "\"";
    while (!value.empty()) {
        const auto c = static_cast<unsigned char>(value.front());
        if (c == '"' || c == '\\') {
            result += '\\';
            result += static_cast<char>(c);
        } else if (c >= 0x20 && c < 0x80) {
            result += static_cast<char>(c);
        } else if (const auto length = c < 0x80 ? 0 : utf8_length(value)) {
            result += value.substr(0, length);
            value.remove_prefix(length);
            continue;
        } else {
            const auto byte = static_cast<std::byte>(c);
            result += "\\u00" + hex(Bytes(&byte, 1));
        }
        value.remove_prefix(1);
    }
    return result + '"';
}

#ifndef _WIN32
std::optional<off_t> complete_audit_length(int fd, off_t length) {
    std::array<char, 4096> buffer;
    while (length > 0) {
        const auto count = std::min<off_t>(length, buffer.size());
        const auto offset = length - count;
        if (::pread(fd, buffer.data(), static_cast<std::size_t>(count), offset) != count) {
            return std::nullopt;
        }
        const auto newline = std::string_view(buffer.data(), static_cast<std::size_t>(count)).rfind('\n');
        if (newline != std::string_view::npos) return offset + static_cast<off_t>(newline) + 1;
        length = offset;
    }
    return 0;
}

bool append_audit(int fd, const ObsdConfig& config, std::string_view line) {
    struct stat info{};
    if (::fstat(fd, &info) != 0 || !S_ISREG(info.st_mode) || ::flock(fd, LOCK_EX) != 0 ||
        ::fstat(fd, &info) != 0) return false;

    const auto original_length = info.st_size;
    const auto boundary = complete_audit_length(fd, original_length);
    if (!boundary || (*boundary != original_length && ::ftruncate(fd, *boundary) != 0)) return false;

    const auto written = config.audit_write ? config.audit_write(fd, line) : ::write(fd, line.data(), line.size());
    if (written == static_cast<std::ptrdiff_t>(line.size()) && ::fsync(fd) == 0) return true;

    // Roll back to the last complete record, preserving any tail repair.
    if (::ftruncate(fd, *boundary) == 0) ::fsync(fd);
    return false;
}
#endif

bool audit(const ObsdConfig& config, std::string_view peer, std::string_view instance,
           const Frame& request, std::string_view status) {
#ifdef _WIN32
    (void)config; (void)peer; (void)instance; (void)request; (void)status;
    return false;
#else
    const auto timestamp = std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();
    const std::string line = "{\"timestamp_ns\":" + std::to_string(timestamp) +
        ",\"peer_cn\":" + quote(peer) + ",\"instance_id\":" + quote(instance) +
        ",\"opcode\":" + quote(opcode_name(request.opcode)) +
        ",\"request_id\":" + std::to_string(request.request_id) + ",\"status\":" + quote(status) + "}\n";
    const int fd = ::open(config.audit_log.c_str(),
                          O_RDWR | O_CREAT | O_APPEND | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600);
    if (fd < 0) return false;
    const bool written = append_audit(fd, config, line);
    return ::close(fd) == 0 && written;
#endif
}

struct SocketIdentity {
    std::uintmax_t device;
    std::uintmax_t inode;
    std::uintmax_t owner;
    bool operator==(const SocketIdentity&) const = default;
};

#ifndef _WIN32
bool trusted_directory(const struct stat& info, bool leaf) {
    return S_ISDIR(info.st_mode) && (info.st_uid == ::geteuid() || info.st_uid == 0) &&
           ((info.st_mode & 0022) == 0 || (!leaf && (info.st_mode & S_ISVTX)));
}

struct DirectoryFd {
    int fd = -1;
    DirectoryFd() = default;
    DirectoryFd(const DirectoryFd&) = delete;
    DirectoryFd& operator=(const DirectoryFd&) = delete;
    ~DirectoryFd() { if (fd >= 0) ::close(fd); }

    void reset(int value) {
        if (fd >= 0) ::close(fd);
        fd = value;
    }
};

bool peer_matches(int fd, std::uintmax_t owner) {
#if defined(__linux__)
    struct ucred peer{};
    socklen_t size = sizeof(peer);
    return ::getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &size) == 0 &&
           size == sizeof(peer) && peer.uid == owner;
#else
    uid_t uid;
    gid_t gid;
    return ::getpeereid(fd, &uid, &gid) == 0 && uid == owner;
#endif
}
#endif

struct PinnedDirectory {
    fs::path path;
#ifndef _WIN32
    DirectoryFd directory;
    struct stat identity{};
#endif

    explicit PinnedDirectory(const fs::path& configured) {
#ifndef _WIN32
        constexpr int flags = O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW;
        path = fs::absolute(configured);

        // Validate the supplied ancestors as well as the resolved path. This
        // allows system aliases such as /tmp on macOS.
        struct stat info{};
        if (::lstat(path.c_str(), &info) == 0 && trusted_directory(info, true)) {
            for (auto parent = path.parent_path(); parent != parent.root_path(); parent = parent.parent_path()) {
                if (::stat(parent.c_str(), &info) != 0 || !trusted_directory(info, false)) {
                    throw std::runtime_error("keel-obsd needs trusted UDS ancestors");
                }
            }
            const auto resolved = fs::canonical(path);
            directory.reset(::open(resolved.root_path().c_str(), flags));
            const auto relative = resolved.relative_path();
            if (directory.fd >= 0 && (::fstat(directory.fd, &info) != 0 ||
                                      !trusted_directory(info, relative.empty()))) {
                directory.reset(-1);
            }
            for (auto part = relative.begin(); directory.fd >= 0 && part != relative.end(); ++part) {
                directory.reset(::openat(directory.fd, part->c_str(), flags));
                if (directory.fd < 0 || ::fstat(directory.fd, &info) != 0 ||
                    !trusted_directory(info, std::next(part) == relative.end())) {
                    directory.reset(-1);
                }
            }
            if (directory.fd >= 0 && ::fstat(directory.fd, &identity) == 0 && current()) return;
        }
#else
        (void)configured;
#endif
        throw std::runtime_error("keel-obsd needs a deployment-owned UDS directory");
    }

    bool current() const {
#ifndef _WIN32
        struct stat info{};
        return ::lstat(path.c_str(), &info) == 0 && trusted_directory(info, true) &&
               info.st_dev == identity.st_dev && info.st_ino == identity.st_ino;
#else
        return false;
#endif
    }

    std::optional<SocketIdentity> socket(const std::string& name) const {
#ifndef _WIN32
        struct stat info{};
        if (::fstatat(directory.fd, name.c_str(), &info, AT_SYMLINK_NOFOLLOW) == 0 &&
            S_ISSOCK(info.st_mode) && (info.st_mode & 07777) == 0600) {
            return SocketIdentity{static_cast<std::uintmax_t>(info.st_dev),
                                  static_cast<std::uintmax_t>(info.st_ino), info.st_uid};
        }
#else
        (void)name;
#endif
        return std::nullopt;
    }
};

bool valid_instance(std::string_view name) {
    return !name.empty() && name.size() <= 255 && name != "." && name != ".." &&
           name.find_first_of("/\\") == name.npos && name.find('\0') == name.npos && valid_utf8(name);
}

std::optional<Frame> unix_exchange(const PinnedDirectory& directory, const std::string& name,
                                   const SocketIdentity& identity, std::chrono::milliseconds timeout,
                                   const Frame& request, Buffer response) {
#ifdef _WIN32
    (void)directory; (void)name; (void)identity; (void)timeout; (void)request; (void)response;
    return std::nullopt;
#else
    const auto unchanged = [&] { return directory.current() && directory.socket(name) == identity; };
    if (!unchanged()) return std::nullopt;

    std::array<std::byte, max_frame> tx;
    const auto size = encode_frame(request, tx);
    if (!size) return std::nullopt;

    UnixTransport transport(name, timeout, directory.directory.fd,
                            [&](int fd) { return peer_matches(fd, identity.owner) && unchanged(); });
    const auto count = transport.exchange(Bytes(tx).first(*size), response);
    if (!count || !unchanged()) return std::nullopt;
    auto reply = decode_frame(response.first(*count));
    if (!reply || reply->opcode != request.opcode ||
        reply->request_id != request.request_id) return std::nullopt;
    if (request.flags == KEEL_OBS_WIRE_LEASE_ADMISSION && reply->status == Status::ok) {
        if (reply->flags != KEEL_OBS_WIRE_LEASE_FRESH &&
            reply->flags != KEEL_OBS_WIRE_LEASE_REPLAYED) return std::nullopt;
    } else if (reply->flags) {
        return std::nullopt;
    }
    return reply;
#endif
}

bool valid_manifest(const std::optional<Frame>& reply) {
    return reply && reply->status == Status::ok && reply->payload.size() == sizeof(keel_obs_manifest_t);
}

bool matches_evidence_build(const Frame& reply, Bytes build) {
    if (reply.status != Status::ok && reply.status != Status::partial) return true;
    if (reply.payload.empty() && reply.status == Status::partial) return true;
    if (reply.opcode == Opcode::overview && reply.status == Status::ok &&
        reply.payload.size() == sizeof(keel_obs_overview_t)) return true;
    const auto expected = hex(build);
    constexpr auto evidence_header = sizeof(keel_obs_evidence_header_t);
    return reply.payload.size() >= evidence_header + expected.size() &&
           std::to_integer<std::size_t>(reply.payload[30]) == expected.size() &&
           reply.payload[31] == std::byte{} &&
           std::ranges::equal(Bytes(reply.payload).subspan(evidence_header, expected.size()),
                              std::as_bytes(std::span(expected)));
}

std::uint64_t remaining_ns(std::uint64_t expiry) {
#ifdef _WIN32
    (void)expiry;
    return 0;
#else
    timespec ts{};
    if (::clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    const auto now = static_cast<std::uint64_t>(ts.tv_sec) * 1'000'000'000 +
                     static_cast<std::uint64_t>(ts.tv_nsec);
    return expiry > now ? expiry - now : 0;
#endif
}

std::string render_catalog(Status status, std::size_t discovered, std::string_view missing,
                           std::string_view instances) {
    const std::string prefix = "{\"schema_version\":1,\"build_id\":null,\"status\":" + quote(status_name(status)) +
        ",\"coverage\":{\"discovered\":" + std::to_string(discovered) + ",\"missing\":[" +
        std::string(missing) + "]},\"budget\":{\"tokenizer_id\":\"byte_bounded\",\"bytes_used\":";
    constexpr std::string_view tokens = ",\"tokens_used\":";
    const std::string suffix = "},\"guardrails\":{},\"data\":{\"instances\":[" +
        std::string(instances) + "]},\"cursor\":null}";

    auto size = prefix.size() + tokens.size() + suffix.size();
    for (;;) {
        const auto count = std::to_string(size);
        const auto next = prefix.size() + tokens.size() + suffix.size() + 2 * count.size();
        if (next == size) return prefix + count + std::string(tokens) + count + suffix;
        size = next;
    }
}

ObsdConfig checked_config(ObsdConfig config) {
    if (!config.max_instances || !config.max_tokens || config.audit_log.empty() ||
        config.uds_timeout <= std::chrono::milliseconds::zero()) {
        throw std::runtime_error("invalid keel-obsd limits or audit log path");
    }
#ifdef _WIN32
    throw std::runtime_error("the Keel observability UDS stub requires POSIX");
#else
    if (config.uds_dir.empty()) {
        throw std::runtime_error("keel-obsd needs a deployment-owned UDS directory");
    }
    return config;
#endif
}

} // namespace

struct ObsdServer::Impl {
    ObsdConfig config;
    PinnedDirectory directory;
    MtlsServerListener listener;

    explicit Impl(ObsdConfig options)
        : config(checked_config(std::move(options))), directory(config.uds_dir),
          listener(config.listen, config.tls) {}

    std::optional<std::size_t> catalog(std::string_view peer, const Frame& request, Buffer response) {
        auto finish = [&](Status status, const std::string& json = {}) {
            audit(config, peer, {}, request, status_name(status));
            return encode_frame({request.opcode, 0, request.request_id, status,
                                 std::as_bytes(std::span(json))}, response);
        };
        if (request.opcode != Opcode::overview || request.payload.size() != sizeof(std::uint64_t)) {
            return finish(Status::bad_request);
        }
        const auto budget = std::min<std::uint64_t>({read_u64(request.payload), config.max_tokens, max_payload});
        const auto denied = render_catalog(Status::denied, 0, "\"token_budget\"", {});
        if (denied.size() > budget) return finish(Status::denied);

        // Keep the lexicographically first eligible names regardless of the
        // filesystem's enumeration order, using storage bounded by the cap.
        std::set<std::string> names;
        bool limited = false;
        std::error_code error;
        if (directory.current()) {
            for (fs::directory_iterator it(directory.path, error), end; !error && it != end; it.increment(error)) {
                auto name = it->path().filename().string();
                if (!valid_instance(name) || !directory.socket(name)) continue;
                names.insert(std::move(name));
                if (names.size() > config.max_instances) {
                    names.erase(std::prev(names.end()));
                    limited = true;
                }
            }
        } else {
            error = std::make_error_code(std::errc::permission_denied);
        }

        std::string rows;
        std::vector<std::size_t> row_ends;
        bool missing_target = false;
        const auto deadline = Clock::now() + std::chrono::seconds(1);
        std::array<std::byte, max_frame> local;
        for (const auto& name : names) {
            const auto identity = directory.socket(name);
            const auto remaining = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now());
            const auto reply = identity && remaining.count() > 0
                ? unix_exchange(directory, name, *identity, std::min(remaining, config.uds_timeout),
                                {Opcode::get_manifest, 0, request.request_id, Status::ok, {}}, local)
                : std::nullopt;
            const bool available = valid_manifest(reply);
            missing_target |= !available;

            const auto row = "{\"instance_id\":" + quote(name) + ",\"build_id\":" +
                (available ? quote(hex(reply->payload.first(KEEL_OBS_BUILD_ID_BYTES))) : "null") +
                ",\"status\":" + quote(available ? "ok" : "unavailable") +
                ",\"coverage\":{\"manifest\":" + (available ? std::string("true") : "false") +
                ",\"missing\":[" + (available ? "\"scheduler_snapshot\"" : "\"manifest\",\"scheduler_snapshot\"") + "]}}";
            if (rows.size() + row.size() > budget) break;
            if (!rows.empty()) rows += ',';
            rows += row;
            row_ends.push_back(rows.size());
        }

        for (;;) {
            std::string missing;
            auto add_missing = [&](std::string_view reason) {
                if (!missing.empty()) missing += ',';
                missing += quote(reason);
            };
            if (error) add_missing("uds_directory");
            if (limited) add_missing("max_instances");
            if (missing_target) add_missing("manifest");
            if (row_ends.size() < names.size()) add_missing("token_budget");
            const auto status = error && names.empty() ? Status::unavailable :
                                missing.empty() ? Status::ok : Status::partial;
            auto json = render_catalog(status, names.size(), missing, rows);
            if (json.size() <= budget) return finish(status, json);
            if (row_ends.empty()) return finish(Status::denied, denied);
            row_ends.pop_back();
            rows.resize(row_ends.empty() ? 0 : row_ends.back());
        }
    }

    std::optional<std::size_t> route(std::string_view peer, const Frame& request, Buffer response) {
        std::string_view instance;
        const bool open = request.opcode == Opcode::open_lease;
        auto finish = [&](Status status, Bytes payload = {}) {
            if (!audit(config, peer, instance, request, status_name(status)) && open) {
                status = Status::denied;
                payload = {};
            }
            return encode_frame({request.opcode, 0, request.request_id, status, payload}, response);
        };
        if (request.flags != obsd_instance_route || request.payload.empty()) return finish(Status::bad_request);
        const auto name_size = std::to_integer<std::size_t>(request.payload.front());
        if (request.payload.size() < 1 + name_size) return finish(Status::bad_request);
        instance = std::string_view(reinterpret_cast<const char*>(request.payload.data() + 1), name_size);
        if (!valid_instance(instance)) return finish(Status::bad_request);
        const auto payload = request.payload.subspan(1 + name_size);
        const bool manifest = request.opcode == Opcode::get_manifest;
        if (manifest ? !payload.empty() : payload.size() < sizeof(keel_obs_auth_t)) {
            return finish(Status::bad_request);
        }

        const std::string name(instance);
        const auto identity = directory.socket(name);
        if (!identity) return finish(Status::unavailable);

        std::array<std::byte, max_frame> local;
        const auto manifest_reply = unix_exchange(directory, name, *identity, config.uds_timeout,
            {Opcode::get_manifest, 0, request.request_id, Status::ok, {}}, local);
        if (!valid_manifest(manifest_reply)) return finish(Status::unavailable);
        if (manifest) return finish(Status::ok, manifest_reply->payload);
        if (!std::ranges::equal(manifest_reply->payload.first(KEEL_OBS_BUILD_ID_BYTES),
                                payload.first(KEEL_OBS_BUILD_ID_BYTES))) return finish(Status::denied);

        // Persist intent before the local stub can turn on any probes.
        if (open && !audit(config, peer, instance, request, "pending")) {
            return encode_frame({request.opcode, 0, request.request_id, Status::denied, {}}, response);
        }
        const auto reply = unix_exchange(directory, name, *identity, config.uds_timeout,
            {request.opcode, open ? KEEL_OBS_WIRE_LEASE_ADMISSION : 0,
             request.request_id, Status::ok, payload}, local);
        if (!reply) return finish(Status::unavailable);

        if (request.opcode == Opcode::overview || request.opcode == Opcode::drill_down ||
            request.opcode == Opcode::causal_slice) {
            if (!matches_evidence_build(*reply, payload.first(KEEL_OBS_BUILD_ID_BYTES))) {
                return finish(Status::unavailable);
            }
        }
        if (!open) return finish(reply->status, reply->payload);

        const bool opened = reply->status == Status::ok && reply->payload.size() == sizeof(keel_obs_lease_t) &&
                            read_u64(reply->payload) != 0;
        const auto status = reply->status == Status::ok && !opened ? Status::unavailable : reply->status;
        if (!audit(config, peer, instance, request, status_name(status))) {
            // Revoke a successful admission when the result cannot be
            // recorded. The stub still owns expiry if the target goes away.
            if (opened && reply->flags == KEEL_OBS_WIRE_LEASE_FRESH) {
                std::array<std::byte, sizeof(keel_obs_close_req_t)> close;
                std::copy_n(payload.begin(), sizeof(keel_obs_auth_t), close.begin());
                std::copy_n(reply->payload.begin(), sizeof(std::uint64_t), close.begin() + sizeof(keel_obs_auth_t));
                unix_exchange(directory, name, *identity, config.uds_timeout,
                              {Opcode::close_lease, 0, request.request_id, Status::ok, close}, local);
            }
            return encode_frame({request.opcode, 0, request.request_id, Status::denied, {}}, response);
        }
        if (!opened) return encode_frame({request.opcode, 0, request.request_id, status, {}}, response);
        std::array<std::byte, sizeof(keel_obs_lease_t)> lease;
        write_u64(lease, read_u64(reply->payload));
        write_u64(Buffer(lease).subspan(8), remaining_ns(read_u64(reply->payload.subspan(8))));
        return encode_frame({request.opcode, obsd_lease_duration | reply->flags,
                             request.request_id, status, lease}, response);
    }
};

ObsdServer::ObsdServer(ObsdConfig config) : impl_(std::make_unique<Impl>(std::move(config))) {}
ObsdServer::~ObsdServer() = default;

std::uint16_t ObsdServer::port() const { return impl_->listener.port(); }

MtlsServerListener::Result ObsdServer::serve_once(std::chrono::milliseconds timeout) {
    return impl_->listener.serve_once(timeout, [&](std::string_view peer, const Frame& request, Buffer response) {
        return request.flags == obsd_cluster_overview ? impl_->catalog(peer, request, response) :
                                                       impl_->route(peer, request, response);
    });
}

Response cluster_overview(Transport& transport, std::size_t max_tokens) {
    std::array<std::byte, sizeof(std::uint64_t)> budget;
    write_u64(budget, max_tokens);
    constexpr std::uint64_t request_id = 1;
    std::array<std::byte, header_size + budget.size()> request;
    const auto length = encode_frame({Opcode::overview, obsd_cluster_overview, request_id, Status::ok, budget},
                                     request);
    std::array<std::byte, max_frame> response;
    const auto count = transport.exchange(Bytes(request).first(*length), response);
    if (count && *count <= response.size()) {
        const auto reply = decode_frame(Bytes(response).first(*count));
        if (reply && reply->opcode == Opcode::overview && !reply->flags && reply->request_id == request_id &&
            reply->payload.size() <= max_tokens) {
            std::string json;
            if (!reply->payload.empty()) {
                json.assign(reinterpret_cast<const char*>(reply->payload.data()), reply->payload.size());
            }
            return {reply->status, std::move(json), reply->payload.size(), {}, 0};
        }
    }
    return {Status::unavailable, {}, 0, {}, 0};
}

} // namespace keel::obs
