#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_os_crypto.h"

#include <algorithm>
#include <array>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <stdexcept>
#include <string_view>
#include <thread>
#include <vector>

#if !defined(_WIN32)
#include <unistd.h>
#else
#include <fcntl.h>
#include <io.h>
#endif

namespace {

void require(bool predicate, const char* message) {
    if (!predicate) throw std::runtime_error(message);
}

unsigned long long deadline() { return keel_monotonic_now_ns() + 3000000000ULL; }

struct Watcher {
    int64_t handle = keel_signal_watch_shutdown();

    Watcher() { require(handle > 0, "install shutdown watcher"); }
    ~Watcher() { keel_signal_close(handle); }
    Watcher(const Watcher&) = delete;
    Watcher& operator=(const Watcher&) = delete;
};

void test_signals() {
#if !defined(_WIN32)
    struct sigaction previous {};
    require(sigaction(SIGTERM, nullptr, &previous) == 0, "read previous SIGTERM handler");
#endif
    int64_t old;
    {
        Watcher watcher;
        old = watcher.handle;
        require(keel_signal_watch_shutdown() == KEEL_OS_BUSY, "reject second watcher");
#if !defined(_WIN32)
        require(kill(getpid(), SIGTERM) == 0, "deliver actual SIGTERM");
#else
        require(keel_signal_notify_test(SIGTERM) == 0, "enqueue synthetic SIGTERM");
#endif
        require(keel_signal_wait(watcher.handle, deadline(), nullptr) == SIGTERM, "receive SIGTERM");
        require(keel_signal_wait(watcher.handle, keel_monotonic_now_ns() + 5000000, nullptr) == 0,
                "signal wait deadline");
        keel_cancel_source_t source;
        keel_cancel_source_init(&source);
        keel_cancel_source_cancel(&source);
        require(keel_signal_wait(watcher.handle, deadline(), keel_cancel_source_token(&source))
                    == KEEL_OS_CANCELED, "cancel signal wait");
    }
#if !defined(_WIN32)
    struct sigaction restored {};
    require(sigaction(SIGTERM, nullptr, &restored) == 0 && restored.sa_handler == previous.sa_handler,
            "restore SIGTERM handler");
#endif
    require(keel_signal_notify_test(SIGINT) == KEEL_OS_CLOSED, "clear signal writer on close");
    Watcher reopened;
    keel_signal_close(old);
    require(keel_signal_trigger_for_test(old, SIGINT) == KEEL_OS_CLOSED, "reject stale generation");
    require(keel_signal_notify_test(SIGINT) == 0, "enqueue SIGINT on new watcher");
    require(keel_signal_wait(reopened.handle, deadline(), nullptr) == SIGINT, "receive SIGINT");

    struct Wait {
        int64_t handle;
        int64_t result = 0;
    } pending{reopened.handle};
    auto* scheduler = keel_local_sched_create(2);
    require(scheduler != nullptr, "create single-carrier scheduler");
    auto wait = [](void* arg) {
        auto& state = *static_cast<Wait*>(arg);
        state.result = keel_signal_wait(state.handle, deadline(), nullptr);
    };
    auto close = [](void* arg) { keel_signal_close(static_cast<Wait*>(arg)->handle); };
    bool started = keel_local_sched_spawn(scheduler, wait, &pending) == KEEL_SPAWN_OK &&
        keel_local_sched_spawn(scheduler, close, &pending) == KEEL_SPAWN_OK;
    bool finished = keel_local_sched_wait_idle(scheduler, deadline());
    keel_local_sched_destroy(scheduler);
    require(started && finished && pending.result == KEEL_OS_CLOSED, "close wakes parked virtual thread");
}

constexpr size_t stream_size = 256 * 1024;
constexpr char literal_arg[] = "two words ; echo injected \"quote\" \\";

struct Capture {
    keel_process_output_t output {};

    Capture() = default;
    ~Capture() { keel_process_output_destroy(&output); }
    Capture(const Capture&) = delete;
    Capture& operator=(const Capture&) = delete;
};

int child_command(int argc, char** argv) {
#if defined(_WIN32)
    _setmode(_fileno(stdout), _O_BINARY);
    _setmode(_fileno(stderr), _O_BINARY);
#endif
    std::string_view mode = argv[1];
    if (mode == "--both-streams") {
        auto write_stream = [](FILE* file, unsigned char byte) {
            std::array<unsigned char, 4096> chunk;
            chunk.fill(byte);
            for (size_t i = 0; i < stream_size / chunk.size(); ++i) {
                if (std::fwrite(chunk.data(), 1, chunk.size(), file) != chunk.size()) return;
            }
        };
        std::thread err(write_stream, stderr, 0xff);
        write_stream(stdout, 0);
        err.join();
        return 17;
    }
    if (mode == "--show-arg") {
        if (argc != 4 || argv[3][0]) return 19;
        std::fputs(argv[2], stdout);
        return 0;
    }
    if (mode == "--sleep") {
        std::this_thread::sleep_for(std::chrono::seconds(15));
        return 0;
    }
#if defined(_WIN32)
    if (mode == "--console-signal") {
        // A fresh console confines the broadcast to this test child.
        if (!FreeConsole() || !AllocConsole()) return 30;
        int64_t watcher = keel_signal_watch_shutdown();
        if (watcher <= 0) return 31;
        bool delivered = GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, 0) &&
            keel_signal_wait(watcher, deadline(), nullptr) == SIGTERM;
        keel_signal_close(watcher);
        FreeConsole();
        return delivered ? 0 : 32;
    }
#endif
    if (mode == "--signal") {
        std::raise(SIGTERM);
        return 18;
    }
    return 99;
}

void test_process(const char* exe) {
    const char* both[] = {exe, "--both-streams", nullptr};
    Capture capture;
    require(keel_process_run(both, stream_size * 2, 3000000000ULL, nullptr, &capture.output) == 0,
            "launch dual-stream child");
    const auto& out = capture.output.stdout_bytes;
    const auto& err = capture.output.stderr_bytes;
    require(capture.output.exit_code == 17 && !capture.output.timed_out, "nonzero child exit");
    require(out.len == stream_size && err.len == stream_size, "drain both pipes beyond OS capacity");
    require(std::all_of(out.data, out.data + out.len, [](auto ch) { return ch == 0; }),
            "stdout binary bytes");
    require(std::all_of(err.data, err.data + err.len, [](auto ch) { return ch == 0xff; }),
            "stderr binary bytes");

    Capture capped;
    require(keel_process_run(both, 129, 3000000000ULL, nullptr, &capped.output) == 0 &&
            capped.output.exit_code == 17 && capped.output.stdout_bytes.len + capped.output.stderr_bytes.len == 129,
            "discard excess output without deadlock");

    const char* echo[] = {exe, "--show-arg", literal_arg, "", nullptr};
    Capture argument;
    require(keel_process_run(echo, 1024, 3000000000ULL, nullptr, &argument.output) == 0 &&
            argument.output.exit_code == 0 && argument.output.stderr_bytes.len == 0,
            "preserve empty and metacharacter arguments");
    require(argument.output.stdout_bytes.len == std::strlen(literal_arg) &&
            std::memcmp(argument.output.stdout_bytes.data, literal_arg, std::strlen(literal_arg)) == 0,
            "no shell interpretation");

    const char* sleep[] = {exe, "--sleep", nullptr};
    Capture timeout;
    auto start = keel_monotonic_now_ns();
    require(keel_process_run(sleep, 0, 50000000, nullptr, &timeout.output) == 0 &&
            timeout.output.timed_out && keel_monotonic_now_ns() - start < 3000000000ULL,
            "terminate and reap sleeping child at deadline");
#if !defined(_WIN32)
    require(timeout.output.signal_num == SIGKILL, "timeout sends SIGKILL");
    const char* signal[] = {exe, "--signal", nullptr};
    Capture signaled;
    require(keel_process_run(signal, 0, 3000000000ULL, nullptr, &signaled.output) == 0 &&
            signaled.output.signal_num == SIGTERM && signaled.output.exit_code == -1 &&
            !signaled.output.timed_out, "report a child terminated by signal");
#else
    const char* console_signal[] = {exe, "--console-signal", nullptr};
    Capture console;
    require(keel_process_run(console_signal, 0, 10000000000ULL, nullptr, &console.output) == 0 &&
            console.output.exit_code == 0 && !console.output.timed_out,
            "deliver real Windows console control event to the isolated child");
#endif

    const char* missing[] = {"keel-test-no-such-program-9c4b", nullptr};
    Capture failed;
    auto status = keel_process_run(missing, 0, 1000000000, nullptr, &failed.output);
    bool rejected = status == KEEL_OS_ERROR;
#if !defined(_WIN32)
    // POSIX also permits the child to report post-spawn exec failure as 127.
    rejected = rejected || (status == 0 && failed.output.exit_code == 127 && !failed.output.timed_out);
#endif
    require(rejected, "missing program fails to execute");
}

std::vector<uint8_t> hex(std::string_view text) {
    auto nibble = [](char c) -> unsigned {
        if (c >= '0' && c <= '9') return static_cast<unsigned>(c - '0');
        if (c >= 'a' && c <= 'f') return static_cast<unsigned>(c - 'a' + 10);
        throw std::runtime_error("bad test vector hex");
    };
    require(text.size() % 2 == 0, "even test vector hex length");
    std::vector<uint8_t> bytes(text.size() / 2);
    for (size_t i = 0; i < bytes.size(); ++i) {
        bytes[i] = static_cast<uint8_t>((nibble(text[2 * i]) << 4) | nibble(text[2 * i + 1]));
    }
    return bytes;
}

void test_random() {
    std::array<uint8_t, 64> random1{}, random2{};
    require(keel_crypto_random_bytes(random1.data(), random1.size()) == 0 &&
            keel_crypto_random_bytes(random2.data(), random2.size()) == 0 &&
            random1 != random2 && std::any_of(random1.begin(), random1.end(), [](auto b) { return b != 0; }),
            "OS random bytes");
    require(keel_crypto_random_bytes(nullptr, 0) == 0 &&
            keel_crypto_random_bytes(nullptr, 1) == KEEL_CRYPTO_INVALID, "random argument bounds");
#if defined(_WIN32)
    require(_putenv_s("KEEL_CSPRNG_FAIL_TEST", "1") == 0, "enable injected RNG failure");
#else
    require(setenv("KEEL_CSPRNG_FAIL_TEST", "1", 1) == 0, "enable injected RNG failure");
#endif
    std::fill(random1.begin(), random1.end(), 0xff);
    int32_t status = keel_crypto_random_bytes(random1.data(), random1.size());
#if defined(_WIN32)
    int reset = _putenv_s("KEEL_CSPRNG_FAIL_TEST", "");
#else
    int reset = unsetenv("KEEL_CSPRNG_FAIL_TEST");
#endif
    require(reset == 0 && status == KEEL_CRYPTO_SYSTEM &&
            std::all_of(random1.begin(), random1.end(), [](auto b) { return b == 0; }),
            "CSPRNG error propagates and clears output");
}

void check_hkdf(const std::vector<uint8_t>& salt, const std::vector<uint8_t>& ikm,
                const std::vector<uint8_t>& info, std::string_view prk_hex, std::string_view okm_hex) {
    const auto expected_prk = hex(prk_hex);
    const auto expected_okm = hex(okm_hex);
    std::array<uint8_t, KEEL_SHA256_SIZE> prk;
    std::vector<uint8_t> output(expected_okm.size());
    require(keel_crypto_hkdf_sha256_extract(salt.data(), salt.size(), ikm.data(), ikm.size(), prk.data()) == 0 &&
            std::equal(prk.begin(), prk.end(), expected_prk.begin(), expected_prk.end()),
            "RFC 5869 extract");
    require(keel_crypto_hkdf_sha256_expand(prk.data(), prk.size(), info.data(), info.size(),
                                         output.data(), output.size()) == 0 && output == expected_okm,
            "RFC 5869 expand");
    std::fill(output.begin(), output.end(), 0);
    require(keel_crypto_hkdf_sha256(salt.data(), salt.size(), ikm.data(), ikm.size(), info.data(), info.size(),
                                  output.data(), output.size()) == 0 && output == expected_okm,
            "RFC 5869 extract and expand");
    require(keel_crypto_hkdf_sha256_expand(prk.data(), prk.size(), nullptr, 0, nullptr, 0) == 0 &&
            keel_crypto_hkdf_sha256_expand(prk.data(), prk.size(), nullptr, 0, output.data(),
                                          KEEL_HKDF_SHA256_MAX + 1) == KEEL_CRYPTO_INVALID &&
            keel_crypto_hkdf_sha256_expand(prk.data(), prk.size() - 1, nullptr, 0,
                                          output.data(), output.size()) == KEEL_CRYPTO_INVALID,
            "HKDF output and PRK bounds");
}

void test_hkdf() {
    // RFC 5869 Appendix A.1, A.2, and A.3 (all SHA-256 test cases).
    std::vector<uint8_t> ikm(22, 0x0b);
    check_hkdf(hex("000102030405060708090a0b0c"), ikm, hex("f0f1f2f3f4f5f6f7f8f9"),
               "077709362c2e32df0ddc3f0dc47bba6390b6c73bb50f9c3122ec844ad7c2b3e5",
               "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865");
    std::vector<uint8_t> long_ikm(80), salt(80), info(80);
    for (size_t i = 0; i < 80; ++i) {
        long_ikm[i] = static_cast<uint8_t>(i);
        salt[i] = static_cast<uint8_t>(0x60 + i);
        info[i] = static_cast<uint8_t>(0xb0 + i);
    }
    check_hkdf(salt, long_ikm, info,
               "06a6b88c5853361a06104c9ceb35b45cef760014904671014a193f40c15fc244",
               "b11e398dc80327a1c8e7f78c596a49344f012eda2d4efad8a050cc4c19afa97c"
               "59045a99cac7827271cb41c65e590e09da3275600c2f09b8367793a9aca3db71"
               "cc30c58179ec3e87c14c01d5c1f3434f1d87");
    check_hkdf({}, ikm, {},
               "19ef24a32c717b167f33a91d6f648bdf96596776afdb6377ac434c1c293ccb04",
               "8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d9d201395faa4b61a96c8");
}

void test_aead() {
    // RFC 8439 section 2.8.2.
    auto key = hex("808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f");
    auto nonce = hex("070000004041424344454647");
    auto aad = hex("50515253c0c1c2c3c4c5c6c7");
    const auto plain = hex("4c616469657320616e642047656e746c656d656e206f662074686520636c617373206f66202739393a20"
                           "4966204920636f756c64206f6666657220796f75206f6e6c79206f6e652074697020666f722074686520"
                           "6675747572652c2073756e73637265656e20776f756c642062652069742e");
    const auto expected = hex("d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d63dbea45e8ca9671282"
                              "fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b3692ddbd7f2d778b8c9803aee328091b58fab3"
                              "24e4fad675945585808b4831d7bc3ff4def08e4b7a9de576d26586cec64b6116"
                              "1ae10b594f09e26a7e902ecbd0600691");
    std::vector<uint8_t> sealed(expected.size());
    std::vector<uint8_t> opened(plain.size());
    require(keel_crypto_chacha20_poly1305_seal(key.data(), nonce.data(), aad.data(), aad.size(),
                                             plain.data(), plain.size(), sealed.data()) == 0 && sealed == expected,
            "RFC 8439 ciphertext and tag");
    require(keel_crypto_chacha20_poly1305_open(key.data(), nonce.data(), aad.data(), aad.size(),
                                             sealed.data(), sealed.size(), opened.data()) == 0 && opened == plain,
            "RFC 8439 decrypt");
    auto reject = [&](uint8_t& corrupt) {
        corrupt ^= 1;
        std::fill(opened.begin(), opened.end(), 0xff);
        int32_t status = keel_crypto_chacha20_poly1305_open(key.data(), nonce.data(), aad.data(), aad.size(),
                                                          sealed.data(), sealed.size(), opened.data());
        corrupt ^= 1;
        require(status == KEEL_CRYPTO_AUTH &&
                std::all_of(opened.begin(), opened.end(), [](auto b) { return b == 0; }),
                "reject tampered AEAD and clear plaintext");
    };
    reject(sealed.front());
    reject(sealed.back());
    reject(aad.front());
    reject(key.front());
    reject(nonce.front());

    std::array<uint8_t, KEEL_POLY1305_TAG_SIZE> empty_tag;
    require(keel_crypto_chacha20_poly1305_seal(key.data(), nonce.data(), nullptr, 0, nullptr, 0,
                                             empty_tag.data()) == 0 &&
            keel_crypto_chacha20_poly1305_open(key.data(), nonce.data(), nullptr, 0, empty_tag.data(),
                                             empty_tag.size(), nullptr) == 0,
            "authenticate empty payload and AAD");
}

} // namespace

int main(int argc, char** argv) {
    if (argc > 1) return child_command(argc, argv);
    try {
        test_signals();
        test_process(argv[0]);
        test_random();
        test_hkdf();
        test_aead();
    } catch (const std::exception& error) {
        std::fprintf(stderr, "runtime OS/crypto: %s\n", error.what());
        return 1;
    }
    return 0;
}
