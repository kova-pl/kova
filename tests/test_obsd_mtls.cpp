#include "keel/obs/obsd_server.hpp"
#include "keel/common/json.hpp"

#include <iostream>

#ifndef _WIN32
#include <atomic>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <map>
#include <set>
#include <sstream>
#include <stdexcept>
#include <thread>
#include <utility>

#include <fcntl.h>
#include <poll.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

extern char** environ;

namespace {

using namespace keel::obs;
using keel::sema::Json;
using keel::sema::JsonReader;
using namespace std::chrono_literals;
namespace fs = std::filesystem;

#define CHECK(condition) do { \
    if (!(condition)) throw std::runtime_error("line " + std::to_string(__LINE__) + ": " #condition); \
} while (false)

struct TempDir {
    fs::path path;

    TempDir() {
        char name[] = "/tmp/keel-obsd-XXXXXX";
        const auto* dir = ::mkdtemp(name);
        CHECK(dir);
        path = dir;
    }

    ~TempDir() {
        std::error_code error;
        fs::remove_all(path, error);
    }
};

void openssl(const fs::path& output, std::vector<std::string> arguments) {
    const auto* binary = std::getenv("OPENSSL");
    arguments.insert(arguments.begin(), binary && *binary ? binary : "openssl");
    std::vector<char*> argv;
    for (auto& arg : arguments) argv.push_back(arg.data());
    argv.push_back(nullptr);

    posix_spawn_file_actions_t actions;
    CHECK(::posix_spawn_file_actions_init(&actions) == 0);
    auto redirect = ::posix_spawn_file_actions_addopen(&actions, 1, output.c_str(),
                                                       O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (!redirect) redirect = ::posix_spawn_file_actions_adddup2(&actions, 1, 2);
    pid_t pid{};
    const auto result = redirect ? redirect :
        ::posix_spawnp(&pid, argv.front(), &actions, nullptr, argv.data(), environ);
    ::posix_spawn_file_actions_destroy(&actions);
    CHECK(result == 0);
    int status{};
    pid_t waited;
    do {
        waited = ::waitpid(pid, &status, 0);
    } while (waited < 0 && errno == EINTR);
    if (waited != pid || !WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        std::ifstream log(output);
        const std::string details{std::istreambuf_iterator<char>(log), std::istreambuf_iterator<char>()};
        throw std::runtime_error("openssl " + arguments[1] + " failed\n" + details);
    }
}

void write_file(const fs::path& path, std::string_view content) {
    std::ofstream file(path);
    file << content;
    file.close();
    CHECK(file);
}

struct Certs {
    const fs::path& dir;

    std::string file(std::string_view name) const { return (dir / name).string(); }

    void make_ca(const std::string& name) const {
        openssl(dir / "openssl.log", {"req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=" + name, "-keyout", file(name + ".key"), "-out", file(name + ".pem"),
                 "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign"});
    }

    void issue(const std::string& name, const std::string& cn, const std::string& ca,
               bool server = false, bool expired = false) const {
        openssl(dir / "openssl.log", {"req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + cn,
                 "-keyout", file(name + ".key"), "-out", file(name + ".csr")});
        std::vector<std::string> args{"ca", "-batch", "-notext", "-config", file("ca.cnf"),
            "-cert", file(ca + ".pem"), "-keyfile", file(ca + ".key"),
            "-extensions", server ? "server_cert" : "client_cert",
            "-in", file(name + ".csr"), "-out", file(name + ".pem")};
        if (expired) args.insert(args.end(), {"-startdate", "20010101000000Z", "-enddate", "20010102000000Z"});
        openssl(dir / "openssl.log", std::move(args));
    }

    explicit Certs(const fs::path& path) : dir(path) {
        make_ca("trusted-ca");
        make_ca("untrusted-ca");
        write_file(dir / "index.txt", {});
        write_file(dir / "serial", "01\n");
        write_file(dir / "ca.cnf",
                   "[ca]\ndefault_ca=issuer\n[issuer]\nunique_subject=no\n"
                   "database=" + file("index.txt") + "\nserial=" + file("serial") +
                   "\nnew_certs_dir=" + dir.string() + "\ndefault_md=sha256\ndefault_days=1\n"
                   "policy=policy\n[policy]\ncommonName=supplied\n"
                   "[server_cert]\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n"
                   "subjectAltName=IP:127.0.0.1\n"
                   "[client_cert]\nbasicConstraints=CA:FALSE\nextendedKeyUsage=clientAuth\n");
        issue("server", "keel-obsd", "trusted-ca", true);
        issue("trusted", "keel-agent", "trusted-ca");
        issue("untrusted", "keel-agent", "untrusted-ca");
        issue("expired", "keel-agent", "trusted-ca", false, true);
    }

    MtlsCredentials credentials(const std::string& name) const {
        return {file(name + ".pem"), file(name + ".key"), file("trusted-ca.pem")};
    }
};

constexpr auto site = KEEL_OBS_TASK_PARK;
constexpr PredicateInstruction predicate[] = {
    {KEEL_OBS_PRED_CONST_I64, 0, 0, 0, 0, 1},
    {KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0}
};
constexpr LeasePlan plan{site, predicate};

keel_obs_status_t snapshot(void*, std::uint16_t opcode, std::uint64_t identity, std::uint32_t generation,
                           const std::uint8_t* build, std::uint8_t* out, std::uint32_t* size) {
    Evidence evidence;
    constexpr std::string_view digits = "0123456789abcdef";
    for (std::size_t i = 0; i < KEEL_OBS_BUILD_ID_BYTES; ++i) {
        evidence.build_id += digits[build[i] >> 4];
        evidence.build_id += digits[build[i] & 15];
    }
    evidence.shards.push_back({0, 1, 0, 0, false, false});
    if (opcode == KEEL_OBS_OP_DRILL_DOWN || opcode == KEEL_OBS_OP_OVERVIEW) {
        keel_obs_entity_snap_t entity{};
        entity.entity_id = identity ? identity : 17;
        entity.generation = generation ? generation : 1;
        entity.wait_kind = KEEL_OBS_WAIT_PARKED;
        evidence.entities.push_back(entity);
    }
    if (opcode == KEEL_OBS_OP_CAUSAL_SLICE) {
        Event event{};
        event.entity_id = 17;
        event.generation = 1;
        event.request_tag = identity;
        event.kind = static_cast<std::uint16_t>(EventKind::handoff);
        event.fields[0] = 18;
        event.fields[1] = 1;
        evidence.events.push_back(event);
    }
    const auto length = encode_evidence(evidence, std::as_writable_bytes(std::span(out, KEEL_OBS_SNAPSHOT_CAP)));
    if (!length) return KEEL_OBS_UNAVAILABLE;
    *size = static_cast<std::uint32_t>(*length);
    return KEEL_OBS_OK;
}

struct Target {
    Credentials credentials{};
    std::unique_ptr<keel_obs_stub_t, decltype(&keel_obs_destroy)> stub{nullptr, keel_obs_destroy};
    std::jthread thread;

    Target(const fs::path& path, std::uint8_t id, bool snapshots) {
        credentials.build_id.fill(static_cast<std::byte>(id));
        credentials.token.fill(static_cast<std::byte>(128 + id));
        keel_obs_config_t config{};
        std::memcpy(config.auth.build_id, credentials.build_id.data(), credentials.build_id.size());
        std::memcpy(config.auth.token, credentials.token.data(), credentials.token.size());
        config.worker_count = 1;
        config.ring_capacity = 8;
        config.attempts_per_worker = 32;
        config.page_units_per_worker = 128;
        config.probe_units = 8;
        config.soft_pressure = 2;
        config.hard_pressure = 4;
        config.max_ttl_ns = 5'000'000'000;
        config.budget_window_ns = 1;
        config.cooldown_ns = 10'000'000;
        config.probe_window_ns = 1'000'000;
        if (snapshots) config.snapshot = snapshot;

        stub.reset(keel_obs_init(&config));
        CHECK(stub);
        const int fd = keel_obs_listen(stub.get(), path.c_str());
        CHECK(fd >= 0);
        thread = std::jthread([stub = stub.get(), fd](std::stop_token stop) {
            while (!stop.stop_requested()) {
                pollfd descriptor{fd, POLLIN, 0};
                if (::poll(&descriptor, 1, 10) > 0) keel_obs_serve_once(stub);
            }
        });
    }

    keel_obs_emit_result_t emit(std::uint64_t entity) const {
        keel_obs_event_rec_t event{};
        event.site_id = site;
        event.entity_id = entity;
        event.request_tag = 42;
        event.generation = 1;
        return keel_obs_emit(stub.get(), 0, event);
    }
};

struct Daemon {
    ObsdServer server;
    std::atomic<unsigned> rejected{0};
    MtlsEndpoint endpoint;
    std::jthread thread;

    explicit Daemon(ObsdConfig config)
        : server(std::move(config)), endpoint{"127.0.0.1", server.port()},
          thread([this](std::stop_token stop) {
              while (!stop.stop_requested()) {
                  if (server.serve_once(10ms) == MtlsServerListener::Result::rejected) ++rejected;
              }
          }) {
        CHECK(endpoint.port != 0);
    }
};

constexpr std::uint64_t alpha_poll_id = 900;
constexpr std::uint64_t beta_poll_id = 901;
constexpr std::uint64_t alpha_close_id = 902;
constexpr std::uint64_t beta_close_id = 903;

Frame exchange_request(Transport& transport, Opcode opcode, std::uint64_t id,
                       std::span<const std::byte> payload, std::span<std::byte> response) {
    std::array<std::byte, header_size + sizeof(keel_obs_poll_req_t)> request;
    const auto length = encode_frame({opcode, 0, id, Status::ok, payload}, request);
    CHECK(length);
    const auto count = transport.exchange(std::span(request).first(*length), response);
    CHECK(count);
    const auto frame = decode_frame(response.first(*count));
    CHECK(frame && frame->opcode == opcode && !frame->flags && frame->request_id == id &&
          frame->status == Status::ok);
    return *frame;
}

void verify_ring(MtlsClientTransport& transport, const Credentials& auth, std::uint64_t lease,
                 std::uint64_t request_id, std::uint64_t expected_entity) {
    keel_obs_poll_req_t payload{};
    std::memcpy(payload.auth.build_id, auth.build_id.data(), auth.build_id.size());
    std::memcpy(payload.auth.token, auth.token.data(), auth.token.size());
    payload.lease_id = lease;
    payload.limit = KEEL_OBS_PAGE_MAX;

    std::array<std::byte, max_frame> response;
    const auto frame = exchange_request(transport, Opcode::poll_ring, request_id,
                                        std::as_bytes(std::span(&payload, 1)), response);
    keel_obs_page_t page{};
    CHECK(frame.payload.size() == offsetof(keel_obs_page_t, records) + sizeof(page.records[0]));
    std::memcpy(&page, frame.payload.data(), frame.payload.size());
    CHECK(page.count == 1 && page.dropped == 0 && page.records[0].entity_id == expected_entity);
}

void verify_close(MtlsClientTransport& transport, const Credentials& auth, std::uint64_t lease,
                  std::uint64_t request_id) {
    keel_obs_close_req_t payload{};
    std::memcpy(payload.auth.build_id, auth.build_id.data(), auth.build_id.size());
    std::memcpy(payload.auth.token, auth.token.data(), auth.token.size());
    payload.lease_id = lease;
    std::array<std::byte, header_size> response;
    CHECK(exchange_request(transport, Opcode::close_lease, request_id,
                           std::as_bytes(std::span(&payload, 1)), response).payload.empty());
}

bool check_audit(std::istream& log) {
    std::map<std::uint64_t, std::set<std::string>> pending;
    std::set<std::string> admitted;
    std::set<std::pair<std::string, std::uint64_t>> closed;
    std::set<std::pair<std::string, std::uint64_t>> polled;
    try {
        for (std::string line; std::getline(log, line);) {
            if (log.eof()) return false;
            const auto record = JsonReader(line).read();
            const auto id = record.at("request_id").number<std::uint64_t>();
            const auto opcode = record.at("opcode").text();
            const auto status = record.at("status").text();
            const auto instance = record.at("instance_id").text();
            if (!id || !record.at("timestamp_ns").number<std::uint64_t>() ||
                record.at("peer_cn").text() != "keel-agent" || opcode.empty() || status.empty() ||
                !std::holds_alternative<std::string>(record.at("instance_id").value)) return false;

            if (opcode == "OpenLease") {
                if (status == "pending") {
                    pending[*id].insert(instance);
                } else {
                    const auto paired = pending[*id].erase(instance);
                    if (status == "ok") {
                        if (!paired) return false;
                        admitted.insert(instance);
                    }
                }
            }
            if (opcode == "CloseLease" && status == "ok") closed.emplace(instance, *id);
            if (opcode == "PollRing" && status == "ok") polled.emplace(instance, *id);
        }
    } catch (const std::runtime_error&) {
        return false;
    }

    return log.eof() && admitted.contains("alpha.sock") && admitted.contains("beta.sock") &&
           closed == decltype(closed){{"alpha.sock", alpha_close_id}, {"beta.sock", beta_close_id}} &&
           polled.contains({"alpha.sock", alpha_poll_id}) && polled.contains({"beta.sock", beta_poll_id});
}

void verify_audit_pairing() {
    const auto record = [](std::string_view instance, std::string_view opcode, std::uint64_t id,
                           std::string_view status) {
        return "{\"timestamp_ns\":1,\"peer_cn\":\"keel-agent\",\"instance_id\":\"" + std::string(instance) +
               "\",\"opcode\":\"" + std::string(opcode) + "\",\"request_id\":" + std::to_string(id) +
               ",\"status\":\"" + std::string(status) + "\"}\n";
    };
    const auto audit = record("alpha.sock", "OpenLease", 1, "pending") +
                       record("beta.sock", "OpenLease", 2, "pending") +
                       record("beta.sock", "OpenLease", 2, "ok") +
                       record("alpha.sock", "PollRing", alpha_poll_id, "ok") +
                       record("beta.sock", "PollRing", beta_poll_id, "ok") +
                       record("alpha.sock", "CloseLease", alpha_close_id, "ok") +
                       record("beta.sock", "CloseLease", beta_close_id, "ok");
    std::istringstream matching(audit + record("alpha.sock", "OpenLease", 1, "ok"));
    std::istringstream mismatched(audit + record("alpha.sock", "OpenLease", 3, "ok"));
    CHECK(check_audit(matching));
    CHECK(!check_audit(mismatched));
}

void verify_retry_after_audit_failure(ObsdConfig config, const Certs& certs,
                                      const Target& target) {
    config.audit_log = certs.dir / "retry.jsonl";
    unsigned results = 0;
    config.audit_write = [&](int fd, std::string_view line) -> std::ptrdiff_t {
        if (line.contains("\"opcode\":\"OpenLease\"") && line.contains("\"status\":\"ok\"") &&
            ++results == 2) return -1;
        return ::write(fd, line.data(), line.size());
    };
    const Daemon daemon(config);
    MtlsClientTransport tls(daemon.endpoint, certs.credentials("trusted"), "alpha.sock");
    Client client(tls, target.credentials, certs.dir / "retry-client.jsonl");
    const std::array<std::byte, 16> key{std::byte{3}};
    const auto lease = client.open_lease(plan, 4000, key);
    CHECK(lease.status == Status::ok);
    CHECK(client.open_lease(plan, 4000, key).status == Status::denied);
    CHECK(target.emit(17) == KEEL_OBS_EMIT_RECORDED);
    const auto retry = client.open_lease(plan, 4000, key);
    CHECK(retry.status == Status::ok && retry.lease_id == lease.lease_id);
    CHECK(client.close_lease(lease.lease_id).status == Status::ok);
}

void verify_expired_translated_replay(ObsdConfig config, const Certs& certs, const Target& target) {
    config.audit_log = certs.dir / "translated-replay.jsonl";
    unsigned results = 0;
    config.audit_write = [&](int fd, std::string_view line) -> std::ptrdiff_t {
        if (line.contains("\"opcode\":\"OpenLease\"") && line.contains("\"status\":\"ok\"") &&
            ++results == 2) {
            // Leave real time on the target lease, but less than this round trip.
            std::this_thread::sleep_for(2700ms);
        }
        return ::write(fd, line.data(), line.size());
    };
    const Daemon daemon(config);
    MtlsClientTransport tls(daemon.endpoint, certs.credentials("trusted"), "alpha.sock", 6s);
    Client client(tls, target.credentials, certs.dir / "translated-client.jsonl");
    const std::array<std::byte, 16> key{std::byte{4}};
    const auto lease = client.open_lease(plan, 4000, key);
    CHECK(lease.status == Status::ok);
    CHECK(client.open_lease(plan, 4000, key).status == Status::expired);
    CHECK(target.emit(17) == KEEL_OBS_EMIT_RECORDED);

    std::ifstream log(config.audit_log);
    CHECK(log);
    for (std::string line; std::getline(log, line);) {
        CHECK(!line.contains("\"opcode\":\"CloseLease\""));
    }
    CHECK(client.close_lease(lease.lease_id).status == Status::ok);
}

struct TestSocket {
    int fd;
    ~TestSocket() { if (fd >= 0) ::close(fd); }
};

sockaddr_un socket_address(const fs::path& path) {
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    CHECK(path.native().size() < sizeof(address.sun_path));
    std::memcpy(address.sun_path, path.c_str(), path.native().size() + 1);
#ifdef __APPLE__
    address.sun_len = sizeof(address);
#endif
    return address;
}

void verify_pinned_socket_directory(ObsdConfig config, const Certs& certs) {
    const auto parent = certs.dir / "ancestor";
    config.uds_dir = parent / "uds";
    CHECK(fs::create_directories(config.uds_dir));
    CHECK(::chmod(parent.c_str(), 0777) == 0);
    bool rejected_ancestor = false;
    try {
        const ObsdServer unsafe(config);
    } catch (const std::runtime_error& error) {
        rejected_ancestor = std::string_view(error.what()).contains("trusted UDS ancestors");
    }
    CHECK(rejected_ancestor);

    CHECK(::chmod(parent.c_str(), 01777) == 0);
    const Target original(config.uds_dir / "alpha.sock", 0x33, true);
    const auto replacement = parent / "replacement";
    CHECK(fs::create_directory(replacement));
    const auto replacement_path = replacement / "alpha.sock";
    const TestSocket impostor{::socket(AF_UNIX, SOCK_STREAM, 0)};
    CHECK(impostor.fd >= 0);
    const auto address = socket_address(replacement_path);
    CHECK(::bind(impostor.fd, reinterpret_cast<const sockaddr*>(&address), sizeof(address)) == 0);
    CHECK(::chmod(replacement_path.c_str(), 0600) == 0);
    CHECK(::listen(impostor.fd, 1) == 0);

    config.audit_log = certs.dir / "directory-swap.jsonl";
    std::atomic<bool> swapped = false;
    config.audit_write = [&](int fd, std::string_view line) -> std::ptrdiff_t {
        if (line.contains("\"status\":\"pending\"")) {
            std::error_code error;
            fs::rename(config.uds_dir, parent / "original", error);
            if (error) return -1;
            fs::rename(replacement, config.uds_dir, error);
            if (error) return -1;
            swapped = true;
        }
        return ::write(fd, line.data(), line.size());
    };
    const Daemon daemon(config);
    MtlsClientTransport tls(daemon.endpoint, certs.credentials("trusted"), "alpha.sock");
    Client client(tls, original.credentials, certs.dir / "directory-swap-client.jsonl");
    const std::array<std::byte, 16> key{std::byte{1}};
    CHECK(client.open_lease(plan, 4000, key).status == Status::unavailable);
    CHECK(swapped);
    CHECK(original.emit(17) == KEEL_OBS_EMIT_INACTIVE);

    pollfd descriptor{impostor.fd, POLLIN, 0};
    const auto ready = ::poll(&descriptor, 1, 0);
    CHECK(ready >= 0);
    if (ready > 0) {
        const TestSocket peer{::accept(impostor.fd, nullptr, nullptr)};
        CHECK(peer.fd >= 0);
        std::byte received;
        CHECK(::recv(peer.fd, &received, sizeof(received), MSG_DONTWAIT) == 0);
    }
}

std::string read_file(const fs::path& path) {
    std::ifstream input(path);
    CHECK(input);
    return {std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
}

std::size_t count_json_records(const std::string& text) {
    CHECK(text.ends_with('\n'));
    std::istringstream log(text);
    std::size_t count = 0;
    for (std::string line; std::getline(log, line);) {
        CHECK(std::holds_alternative<Json::Object>(JsonReader(line).read().value));
        ++count;
    }
    return count;
}

void verify_audit_append_recovery(ObsdConfig config, const Certs& certs, const Target& target) {
    config.audit_log = certs.dir / "recovery.jsonl";
    const std::string complete = "{\"status\":\"existing\"}\n";
    write_file(config.audit_log, complete + "{\"status\":\"" + std::string(5000, 'x'));
    std::atomic<bool> short_write = false;
    config.audit_write = [&](int fd, std::string_view line) -> std::ptrdiff_t {
        if (line.contains("\"status\":\"pending\"") && short_write.exchange(false)) {
            const auto half = line.size() / 2;
            const auto written = ::write(fd, line.data(), half);
            CHECK(written == static_cast<std::ptrdiff_t>(half));
            return written;
        }
        return ::write(fd, line.data(), line.size());
    };
    const Daemon daemon(config);
    MtlsClientTransport tls(daemon.endpoint, certs.credentials("trusted"), "alpha.sock");
    CHECK(cluster_overview(tls, 8192).status == Status::ok);
    const auto repaired = read_file(config.audit_log);
    CHECK(repaired.starts_with(complete) && count_json_records(repaired) == 2);

    Client client(tls, target.credentials, certs.dir / "recovery-client.jsonl");
    const std::array<std::byte, 16> key{std::byte{5}};
    short_write = true;
    CHECK(client.open_lease(plan, 4000, key).status == Status::denied);
    CHECK(!short_write && target.emit(17) == KEEL_OBS_EMIT_INACTIVE);
    CHECK(read_file(config.audit_log) == repaired);

    const auto lease = client.open_lease(plan, 4000, key);
    CHECK(lease.status == Status::ok);
    CHECK(client.close_lease(lease.lease_id).status == Status::ok);
    CHECK(count_json_records(read_file(config.audit_log)) == 5);
}

void verify_utf8_instance_names(ObsdConfig config, const Certs& certs) {
    config.uds_dir = certs.dir / "utf8";
    config.audit_log = certs.dir / "utf8.jsonl";
    CHECK(fs::create_directory(config.uds_dir));
    const std::string valid_name = "\xc3\x83.sock";
    const std::string invalid_name = "\xc3.sock";
    const Target valid(config.uds_dir / valid_name, 0x44, true);

    const auto invalid_path = config.uds_dir / invalid_name;
    const auto address = socket_address(invalid_path);
    const TestSocket invalid{::socket(AF_UNIX, SOCK_STREAM, 0)};
    CHECK(invalid.fd >= 0);
    if (::bind(invalid.fd, reinterpret_cast<const sockaddr*>(&address), sizeof(address)) == 0) {
        CHECK(::chmod(invalid_path.c_str(), 0600) == 0);
        CHECK(::listen(invalid.fd, 1) == 0);
    } else {
        // Filesystems such as APFS reject malformed UTF-8 at bind time.
        CHECK(errno == EILSEQ);
    }

    const Daemon daemon(config);
    MtlsClientTransport valid_tls(daemon.endpoint, certs.credentials("trusted"), valid_name);
    const auto catalog = cluster_overview(valid_tls, 8192);
    CHECK(catalog.status == Status::ok);
    const auto json = JsonReader(catalog.json).read();
    const auto& instances = json.at("data").at("instances").items();
    CHECK(instances.size() == 1 && instances.front().at("instance_id").text() == valid_name);
    CHECK(instances.front().at("status").text() == "ok");
    Client client(valid_tls, valid.credentials, certs.dir / "utf8-client.jsonl");
    CHECK(client.overview(3000).status == Status::ok);

    for (const std::string_view invalid_id : {invalid_name.c_str(), "\xc0\xaf.sock",
                                             "\xed\xa0\x80.sock", "\xf4\x90\x80\x80.sock"}) {
        MtlsClientTransport invalid_tls(daemon.endpoint, certs.credentials("trusted"), std::string(invalid_id));
        Client bad(invalid_tls, valid.credentials, certs.dir / "utf8-client.jsonl");
        CHECK(bad.overview(3000).status == Status::bad_request);
    }
}

void run_suite() {
    verify_audit_pairing();
    const TempDir temp;
    const Certs certs(temp.path);
    const auto uds_dir = temp.path / "uds";
    CHECK(fs::create_directory(uds_dir));
    Target alpha(uds_dir / "alpha.sock", 0x11, true);
    Target beta(uds_dir / "beta.sock", 0x22, false);
    fs::create_symlink(uds_dir / "alpha.sock", uds_dir / "alias.sock");
    write_file(uds_dir / "regular.sock", {});

    ObsdConfig config;
    config.listen = {"127.0.0.1", 0};
    config.tls = certs.credentials("server");
    config.uds_dir = uds_dir;
    config.audit_log = temp.path / "cluster.jsonl";
    config.max_tokens = 800;
    const Daemon daemon(config);

    MtlsClientTransport alpha_tls(daemon.endpoint, certs.credentials("trusted"), "alpha.sock");
    MtlsClientTransport beta_tls(daemon.endpoint, certs.credentials("trusted"), "beta.sock");
    const auto overview = cluster_overview(alpha_tls, 8192);
    CHECK(overview.status == Status::ok && overview.tokens_used == overview.json.size() &&
          overview.tokens_used <= config.max_tokens);
    CHECK(overview.json.contains("\"instance_id\":\"alpha.sock\"") &&
          overview.json.contains("\"instance_id\":\"beta.sock\"") &&
          overview.json.contains(std::string(64, '1')) && overview.json.contains(std::string(64, '2')) &&
          overview.json.contains("\"coverage\":{\"manifest\":true"));
    CHECK(!overview.json.contains("alias.sock") && !overview.json.contains("regular.sock"));
    CHECK(overview.json.contains("\"tokens_used\":" + std::to_string(overview.tokens_used)));
    const auto short_overview = cluster_overview(alpha_tls, overview.tokens_used - 1);
    CHECK(short_overview.status == Status::partial && short_overview.tokens_used < overview.tokens_used &&
          short_overview.json.contains("token_budget"));
    const auto tiny_overview = cluster_overview(alpha_tls, 1);
    CHECK(tiny_overview.status == Status::denied && tiny_overview.json.empty());
    {
        auto capped_config = config;
        capped_config.max_tokens = overview.tokens_used - 1;
        const Daemon capped(capped_config);
        MtlsClientTransport capped_tls(capped.endpoint, certs.credentials("trusted"));
        CHECK(cluster_overview(capped_tls, 8192).json == short_overview.json);
    }

    Client first(alpha_tls, alpha.credentials, temp.path / "first.jsonl");
    Client second(beta_tls, beta.credentials, temp.path / "second.jsonl");
    CHECK(first.overview(3000).status == Status::ok);
    CHECK(second.overview(3000).status == Status::partial);
    CHECK(first.overview(1).status == Status::denied);
    Client wrong_build(beta_tls, alpha.credentials, temp.path / "client.jsonl");
    CHECK(wrong_build.overview(3000).status == Status::denied);
    auto wrong_token = beta.credentials;
    wrong_token.token = alpha.credentials.token;
    Client unauthorized(beta_tls, wrong_token, temp.path / "client.jsonl");
    CHECK(unauthorized.overview(3000).status == Status::denied);

    std::array<std::byte, 16> open_key{std::byte{1}};
    const auto first_lease = first.open_lease(plan, 4000, open_key);
    const auto second_lease = second.open_lease(plan, 4000, open_key);
    CHECK(first_lease.status == Status::ok && first_lease.lease_id != 0);
    CHECK(second_lease.status == Status::ok && second_lease.lease_id == first_lease.lease_id);
    CHECK(first.open_lease(plan, 5000, open_key).lease_id == first_lease.lease_id);
    CHECK(alpha.emit(17) == KEEL_OBS_EMIT_RECORDED && beta.emit(99) == KEEL_OBS_EMIT_RECORDED);
    const auto drill = first.drill_down(first_lease.lease_id, 17, 1, 1500);
    CHECK(drill.status == Status::ok && drill.tokens_used <= 1500 && drill.json.contains("\"entity_id\":17"));
    const auto slice = first.causal_slice(first_lease.lease_id, 42, 1500);
    CHECK(slice.status == Status::ok && slice.tokens_used <= 1500 && slice.json.contains("task_handoff"));
    verify_ring(alpha_tls, alpha.credentials, first_lease.lease_id, alpha_poll_id, 17);
    verify_ring(beta_tls, beta.credentials, second_lease.lease_id, beta_poll_id, 99);
    verify_close(alpha_tls, alpha.credentials, first_lease.lease_id, alpha_close_id);
    CHECK(alpha.emit(18) == KEEL_OBS_EMIT_INACTIVE && beta.emit(100) == KEEL_OBS_EMIT_RECORDED);
    const auto ring_slice = second.causal_slice(second_lease.lease_id, 42, 2000);
    CHECK(ring_slice.status == Status::partial && ring_slice.tokens_used <= 2000 &&
          ring_slice.json.contains("scheduler_snapshot"));
    verify_close(beta_tls, beta.credentials, second_lease.lease_id, beta_close_id);

    MtlsClientTransport untrusted(daemon.endpoint, certs.credentials("untrusted"));
    MtlsClientTransport no_cert(daemon.endpoint, {{}, {}, certs.file("trusted-ca.pem")});
    MtlsClientTransport expired(daemon.endpoint, certs.credentials("expired"));
    CHECK(cluster_overview(untrusted, 8192).status == Status::unavailable);
    CHECK(cluster_overview(no_cert, 8192).status == Status::unavailable);
    CHECK(cluster_overview(expired, 8192).status == Status::unavailable);
    // A valid exchange after the failures synchronizes with the serial listener.
    CHECK(cluster_overview(alpha_tls, 8192).status == Status::ok);
    CHECK(daemon.rejected == 3);
    std::ifstream audit(config.audit_log);
    CHECK(check_audit(audit));

    verify_retry_after_audit_failure(config, certs, alpha);
    verify_expired_translated_replay(config, certs, alpha);
    verify_pinned_socket_directory(config, certs);
    verify_audit_append_recovery(config, certs, alpha);
    verify_utf8_instance_names(config, certs);

    config.audit_log = temp.path / "unwritable";
    CHECK(fs::create_directory(config.audit_log));
    config.max_instances = 1;
    const Daemon blocked(config);
    MtlsClientTransport blocked_tls(blocked.endpoint, certs.credentials("trusted"), "alpha.sock");
    const auto limited = cluster_overview(blocked_tls, 8192);
    CHECK(limited.status == Status::partial && limited.json.contains("\"instance_id\":\"alpha.sock\"") &&
          !limited.json.contains("beta.sock") && limited.json.contains("max_instances"));
    Client denied(blocked_tls, alpha.credentials, temp.path / "denied.jsonl");
    open_key[0] = std::byte{2};
    CHECK(denied.open_lease(plan, 4000, open_key).status == Status::denied);
    CHECK(alpha.emit(17) == KEEL_OBS_EMIT_INACTIVE);

    // A denied cluster admission must leave the idempotency key unconsumed.
    const auto retry = first.open_lease(plan, 4000, open_key);
    CHECK(retry.status == Status::ok);
    CHECK(first.close_lease(retry.lease_id).status == Status::ok);
}

} // namespace
#endif

int main() {
#ifdef _WIN32
    std::cout << "Skipped keel-obsd mTLS integration test because the runtime UDS stub requires POSIX\n";
#else
    try {
        run_suite();
        std::cout << "keel-obsd mTLS integration tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << "keel-obsd mTLS integration test failed: " << error.what() << '\n';
        return 1;
    }
#endif
}
