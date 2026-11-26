#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_os_crypto.h"

#include <csignal>
#include <cstdio>
#include <exception>
#include <stdexcept>

#if !defined(_WIN32)
#include <unistd.h>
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

} // namespace

int main() {
    try {
        test_signals();
    } catch (const std::exception& error) {
        std::fprintf(stderr, "runtime OS/crypto: %s\n", error.what());
        return 1;
    }
    return 0;
}
