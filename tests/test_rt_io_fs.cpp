#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <semaphore>
#include <thread>

#if !defined(_WIN32)
#include <unistd.h>
#endif

namespace {

using namespace std::chrono_literals;
constexpr uint64_t second_ns = 1'000'000'000;

void require(bool check, const char* message) {
    if (check) return;
    std::fprintf(stderr, "%s\n", message);
    std::abort();
}

struct IoPair {
    intptr_t reader;
    intptr_t writer;
};

IoPair make_io_pair() {
#if defined(_WIN32)
    const SOCKET listener = socket(AF_INET, SOCK_STREAM, 0);
    require(listener != INVALID_SOCKET, "could not create listener");
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int size = sizeof(addr);
    require(bind(listener, reinterpret_cast<sockaddr*>(&addr), size) == 0 &&
                getsockname(listener, reinterpret_cast<sockaddr*>(&addr), &size) == 0 &&
                listen(listener, 1) == 0,
            "could not listen on loopback");
    const SOCKET writer = socket(AF_INET, SOCK_STREAM, 0);
    require(writer != INVALID_SOCKET && connect(writer, reinterpret_cast<sockaddr*>(&addr), size) == 0,
            "could not connect loopback socket");
    const SOCKET reader = accept(listener, nullptr, nullptr);
    closesocket(listener);
    require(reader != INVALID_SOCKET, "could not accept loopback socket");
    return {static_cast<intptr_t>(reader), static_cast<intptr_t>(writer)};
#else
    int fds[2];
    require(pipe(fds) == 0, "could not create pipe");
    return {fds[0], fds[1]};
#endif
}

void write_payload(intptr_t fd, char byte) {
#if defined(_WIN32)
    require(send(static_cast<SOCKET>(fd), &byte, 1, 0) == 1, "socket write failed");
#else
    require(write(static_cast<int>(fd), &byte, 1) == 1, "pipe write failed");
#endif
}

void read_payload(intptr_t fd, char expected) {
    char byte = 0;
#if defined(_WIN32)
    require(recv(static_cast<SOCKET>(fd), &byte, 1, 0) == 1, "socket read failed");
#else
    require(read(static_cast<int>(fd), &byte, 1) == 1, "pipe read failed");
#endif
    require(byte == expected, "incorrect payload");
}

void before_park(void* arg, keel_switch_stage_t stage) {
    if (stage == KEEL_SWITCH_BEFORE_PARK) static_cast<std::binary_semaphore*>(arg)->release();
}

struct ReadWait {
    keel_reactor_t* reactor;
    intptr_t fd;
    keel_cancel_state_t* cancel = nullptr;
    std::binary_semaphore parking{0};
    std::binary_semaphore done{0};
    keel_io_err_t result = KEEL_IO_OTHER;
};

void wait_for_read(void* arg) {
    auto& wait = *static_cast<ReadWait*>(arg);
    keel_carrier_set_switch_observer(before_park, &wait.parking);
    wait.result = keel_reactor_wait_fd(wait.reactor, wait.fd, KEEL_REACTOR_READ,
                                      wait.cancel, keel_monotonic_now_ns() + 4 * second_ns);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    if (wait.result == KEEL_IO_OK) read_payload(wait.fd, 'R');
    wait.done.release();
}

void heartbeat(void* arg) {
    static_cast<std::binary_semaphore*>(arg)->release();
}

void test_read_interleaving(bool work_stealing) {
    auto* reactor = keel_reactor_create();
    require(reactor, "reactor creation failed");
    auto pair = make_io_pair();
    ReadWait reader{reactor, pair.reader};
    std::binary_semaphore beat{0};
    auto* local = work_stealing ? nullptr : keel_local_sched_create(4);
    auto* ws = work_stealing ? keel_ws_sched_create(2, 4) : nullptr;
    require(local || ws, "scheduler creation failed");
    auto spawn = [&](keel_coro_fn_t fn, void* arg) {
        return ws ? keel_ws_sched_spawn(ws, fn, arg) : keel_local_sched_spawn(local, fn, arg);
    };
    require(spawn(wait_for_read, &reader) == KEEL_SPAWN_OK, "could not spawn reader");
    std::thread producer([&] {
        require(reader.parking.try_acquire_for(2s), "reader did not reach park");
        require(spawn(heartbeat, &beat) == KEEL_SPAWN_OK, "could not spawn heartbeat");
        require(beat.try_acquire_for(2s), "parked reader held up heartbeat");
        require(!reader.done.try_acquire(), "reader woke without input");
        write_payload(pair.writer, 'R');
    });
    const auto deadline = keel_monotonic_now_ns() + 5 * second_ns;
    require(ws ? keel_ws_sched_wait_idle(ws, deadline) : keel_local_sched_wait_idle(local, deadline),
            "scheduler failed to drain");
    producer.join();
    require(reader.done.try_acquire() && reader.result == KEEL_IO_OK, "reader did not complete");
    if (ws) keel_ws_sched_destroy(ws);
    else keel_local_sched_destroy(local);
    require(keel_reactor_close_fd(reactor, pair.reader) == KEEL_IO_OK, "reader close failed");
    require(keel_reactor_close_fd(reactor, pair.writer) == KEEL_IO_OK, "writer close failed");
    keel_reactor_destroy(reactor);
}

void test_reactor_deadlines_and_cancel() {
    auto* reactor = keel_reactor_create();
    require(reactor, "reactor creation failed");
    auto pair = make_io_pair();
    auto now = keel_monotonic_now_ns();
    require(keel_reactor_sleep_ns(reactor, 5'000'000, nullptr) == KEEL_IO_OK &&
                keel_monotonic_now_ns() - now >= 5'000'000,
            "raw thread timer expired early");
    require(keel_reactor_wait_fd(reactor, pair.reader, KEEL_REACTOR_READ, nullptr,
                                  keel_monotonic_now_ns() + 5'000'000) == KEEL_IO_WOULD_BLOCK,
            "fd deadline did not expire");
    require(keel_reactor_wait_fd(reactor, pair.writer, KEEL_REACTOR_WRITE, nullptr,
                                  keel_monotonic_now_ns() + second_ns) == KEEL_IO_OK,
            "writable endpoint did not wake");

    keel_cancel_source_t source;
    keel_cancel_source_init(&source);
    keel_cancel_state_t child;
    keel_cancel_init(&child, keel_cancel_source_token(&source), 0);
    ReadWait reader{reactor, pair.reader, &child};
    auto* sched = keel_local_sched_create(2);
    require(sched && keel_local_sched_spawn(sched, wait_for_read, &reader) == KEEL_SPAWN_OK,
            "could not spawn cancellable reader");
    std::thread canceler([&] {
        require(reader.parking.try_acquire_for(2s), "cancellable reader did not park");
        keel_cancel_source_cancel(&source);
        require(reader.done.try_acquire_for(2s), "cancellation failed to wake reader");
    });
    require(keel_local_sched_wait_idle(sched, keel_monotonic_now_ns() + 3 * second_ns),
            "cancellable scheduler failed to drain");
    canceler.join();
    require(reader.result == KEEL_IO_CANCELED, "parent cancellation did not propagate to reader");
    require(keel_reactor_sleep_ns(reactor, second_ns, &child) == KEEL_IO_CANCELED,
            "timer did not observe preexisting cancellation");
    keel_local_sched_destroy(sched);

    ReadWait closing{reactor, pair.reader};
    std::thread raw_waiter(wait_for_read, &closing);
    require(closing.parking.try_acquire_for(2s), "raw reader did not park");
    require(keel_reactor_close_fd(reactor, pair.reader) == KEEL_IO_OK, "watched close failed");
    raw_waiter.join();
    require(closing.result == KEEL_IO_CLOSED, "raw reader did not observe close");
    require(keel_reactor_close_fd(reactor, pair.writer) == KEEL_IO_OK, "writer close failed");

    ReadWait timer{reactor, -1};
    std::thread sleeper([&] {
        keel_carrier_set_switch_observer(before_park, &timer.parking);
        timer.result = keel_reactor_sleep_ns(reactor, 4 * second_ns, nullptr);
        keel_carrier_set_switch_observer(nullptr, nullptr);
    });
    require(timer.parking.try_acquire_for(2s), "shutdown timer did not park");
    keel_reactor_destroy(reactor);
    sleeper.join();
    require(timer.result == KEEL_IO_CLOSED, "shutdown did not release timer");
}

#if !defined(_WIN32)
void test_reactor_descriptor_reuse() {
    auto* reactor = keel_reactor_create();
    require(reactor, "reactor creation failed");
    auto old_pair = make_io_pair();
    auto replacement = make_io_pair();
    const int reused_fd = static_cast<int>(old_pair.reader);
    const int old_alias = dup(reused_fd);
    require(old_alias >= 0, "could not retain old pipe identity");
    ReadWait old{reactor, reused_fd};
    std::thread original(wait_for_read, &old);
    require(old.parking.try_acquire_for(2s), "old reader did not park");
    require(keel_reactor_close_fd(reactor, reused_fd) == KEEL_IO_OK, "watched fd close failed");
    require(dup2(static_cast<int>(replacement.reader), reused_fd) == reused_fd, "fd reuse failed");
    original.join();
    require(old.result == KEEL_IO_CLOSED, "old waiter did not see close");

    ReadWait current{reactor, reused_fd};
    std::thread renewed(wait_for_read, &current);
    require(current.parking.try_acquire_for(2s), "replacement reader did not park");
    write_payload(old_pair.writer, 'x');
    require(!current.done.try_acquire_for(20ms), "old pipe woke the replacement descriptor");
    write_payload(replacement.writer, 'R');
    require(current.done.try_acquire_for(2s), "replacement readiness was lost");
    renewed.join();
    require(current.result == KEEL_IO_OK, "replacement reader failed");
    require(keel_reactor_close_fd(reactor, reused_fd) == KEEL_IO_OK, "replacement close failed");
    require(close(old_alias) == 0 && close(static_cast<int>(old_pair.writer)) == 0 &&
                close(static_cast<int>(replacement.reader)) == 0 &&
                close(static_cast<int>(replacement.writer)) == 0,
            "pipe cleanup failed");
    keel_reactor_destroy(reactor);
}
#endif

}  // namespace

int main() {
    test_read_interleaving(false);
    test_read_interleaving(true);
    test_reactor_deadlines_and_cancel();
#if !defined(_WIN32)
    test_reactor_descriptor_reuse();
#endif
    return 0;
}
