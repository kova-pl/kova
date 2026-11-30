#include "obs_windows/transport.h"
#include "keel/obs/mtls_transport.hpp"

#include <atomic>
#include <cstring>
#include <iostream>
#include <stdexcept>
#include <thread>

#ifdef _WIN32
#include <windows.h>
#endif

using namespace std::chrono_literals;
using namespace keel::obs;

#define CHECK(condition) do { if (!(condition)) throw std::runtime_error(#condition); } while (false)

#ifdef _WIN32
static void libraries() {
    // Report the actual modules so fallback installations cannot mask a broken
    // executable-directory lookup in the Unicode deployment regression.
    const wchar_t *names[] = {L"libcrypto-3.dll", L"libssl-3.dll",
                             L"libcrypto-3-x64.dll", L"libssl-3-x64.dll",
                             L"libcrypto-3-arm64.dll", L"libssl-3-arm64.dll"};
    unsigned count = 0;
    for (const auto *name : names) {
        HMODULE module = GetModuleHandleW(name);
        if (!module) continue;
        wchar_t path[MAX_PATH];
        DWORD size = GetModuleFileNameW(module, path, MAX_PATH);
        CHECK(size && size < MAX_PATH);
        const auto utf8 = std::filesystem::path(path).u8string();
        std::cout.write(reinterpret_cast<const char *>(utf8.data()),
                        static_cast<std::streamsize>(utf8.size())) << '\n';
        ++count;
    }
    CHECK(count == 2);
}
#endif

static keel_obs_config_t runtime_config() {
    keel_obs_config_t config{};
    std::memset(config.auth.token, 0x11, sizeof(config.auth.token));
    std::memset(config.auth.build_id, 0x22, sizeof(config.auth.build_id));
    config.worker_count = 1;
    config.ring_capacity = 8;
    config.attempts_per_worker = config.page_units_per_worker = 32;
    config.probe_units = 8;
    config.soft_pressure = 2;
    config.hard_pressure = 4;
    config.max_ttl_ns = 5'000'000'000;
    config.budget_window_ns = 1;
    config.cooldown_ns = config.probe_window_ns = 100'000'000;
    return config;
}

static int client(int argc, char **argv) {
    CHECK(argc == 7);
    MtlsClientTransport transport({argv[3], static_cast<std::uint16_t>(std::stoi(argv[2]))},
                                   {argv[4], argv[5], argv[6]});
    const auto config = runtime_config();
    std::array<std::byte, max_frame> tx{}, rx{};
    auto exchange = [&](Opcode op, std::span<const std::byte> payload) {
        auto size = encode_frame({op, 0, 42, Status::ok, payload}, tx);
        CHECK(size);
        auto count = transport.exchange(std::span(tx).first(*size), rx);
        CHECK(count);
        auto reply = decode_frame(std::span(rx).first(*count));
        CHECK(reply);
        return *reply;
    };
    const auto manifest = exchange(Opcode::get_manifest, {});
    CHECK(manifest.status == Status::ok && manifest.payload.size() == sizeof(keel_obs_manifest_t));
    CHECK(std::memcmp(manifest.payload.data(), config.auth.build_id, sizeof(config.auth.build_id)) == 0);
    CHECK(exchange(Opcode::overview, std::as_bytes(std::span(&config.auth, 1))).status == Status::ok);
    auto wrong = config.auth;
    wrong.token[0] ^= 1;
    CHECK(exchange(Opcode::overview, std::as_bytes(std::span(&wrong, 1))).status == Status::denied);
    Credentials credentials{};
    std::memcpy(credentials.build_id.data(), config.auth.build_id, sizeof(config.auth.build_id));
    std::memcpy(credentials.token.data(), config.auth.token, sizeof(config.auth.token));
    Client semantic_client(transport, credentials, std::filesystem::path(argv[4]).parent_path() / "client.jsonl");
    const PredicateInstruction instructions[] = {
        {KEEL_OBS_PRED_CONST_I64, 0, 0, 0, 0, 1}, {KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0}
    };
    std::array<std::byte, 16> key{std::byte{2}};
    const auto lease = semantic_client.open_lease({KEEL_OBS_TASK_PARK, instructions}, 2000, key);
    CHECK(lease.status == Status::ok && lease.lease_id);
    CHECK(semantic_client.close_lease(lease.lease_id).status == Status::ok);
    return 0;
}

static int server(int argc, char **argv) {
    CHECK(argc == 5);
    const auto config = runtime_config();
    std::unique_ptr<keel_obs_stub_t, decltype(&keel_obs_destroy)> stub(keel_obs_init(&config), keel_obs_destroy);
    CHECK(stub); // Includes Windows' default monotonic clock.
    keel_obs_windows_tls_config_t tls{argv[2], argv[3], argv[4], "keel-agent", 0, 250};
    CHECK(keel_obs_windows_listen(nullptr, &tls) == -1);
    CHECK(keel_obs_windows_listen(stub.get(), nullptr) == -1);
    auto invalid = tls;
    invalid.timeout_ms = 0;
    CHECK(keel_obs_windows_listen(stub.get(), &invalid) == -1);
    invalid = tls;
    invalid.peer_cn = "";
    CHECK(keel_obs_windows_listen(stub.get(), &invalid) == -1);
    invalid = tls;
    invalid.key_file = tls.ca_file; // Invalid credentials must leave the stub reusable.
    CHECK(keel_obs_windows_listen(stub.get(), &invalid) == -1);
    for (;;) {
        int port = keel_obs_windows_listen(stub.get(), &tls);
        CHECK(port > 0);
#ifdef _WIN32
        if (std::string_view(argv[1]) == "libraries") {
            libraries();
            return 0;
        }
#endif
        CHECK(keel_obs_windows_listen(stub.get(), &tls) == -1);
        CHECK(keel_obs_serve_once(stub.get()) == -1); // Nonblocking, idle listener.
        std::atomic<unsigned> served{0};
        std::jthread worker([&](std::stop_token stop) {
            while (!stop.stop_requested()) {
                if (keel_obs_serve_once(stub.get()) == 0) ++served;
                std::this_thread::sleep_for(1ms);
            }
        });
        std::cout << port << std::endl;
        char command = 0;
        std::cin >> command;
        worker.request_stop();
        worker.join();
        if (std::string_view(argv[1]) == "shutdown") {
            std::cout << "served " << served.load() << std::endl;
        }
        if (command == 'd') break; // Exercise destroy while the listener is live.
        keel_obs_windows_stop(stub.get());
        keel_obs_windows_stop(stub.get());
        CHECK(keel_obs_serve_once(stub.get()) == -1);
        if (command != 'r') break;
    }
    stub.reset();
    std::cout << "stopped" << std::endl;
    return 0;
}

int main(int argc, char **argv) {
    try {
        CHECK(argc > 1);
        return std::string_view(argv[1]) == "client" ? client(argc, argv) : server(argc, argv);
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
