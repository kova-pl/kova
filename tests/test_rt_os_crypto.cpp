#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_os_crypto.h"

#include <algorithm>
#include <array>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <exception>
#include <stdexcept>
#include <string_view>
#include <thread>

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
#endif

    const char* missing[] = {"keel-test-no-such-program-9c4b", nullptr};
    Capture failed;
    require(keel_process_run(missing, 0, 100000000, nullptr, &failed.output) == KEEL_OS_ERROR,
            "missing program returns spawn error");
}

} // namespace

int main(int argc, char** argv) {
    if (argc > 1) return child_command(argc, argv);
    try {
        test_signals();
        test_process(argv[0]);
    } catch (const std::exception& error) {
        std::fprintf(stderr, "runtime OS/crypto: %s\n", error.what());
        return 1;
    }
    return 0;
}
