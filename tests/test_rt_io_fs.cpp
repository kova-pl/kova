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

struct OffloadCall {
    keel_offload_pool_t* pool;
    keel_cancel_state_t* cancel = nullptr;
    bool block = false;
    std::binary_semaphore entered{0};
    std::binary_semaphore release{0};
    std::binary_semaphore parking{0};
    std::binary_semaphore done{0};
    keel_io_err_t result = KEEL_IO_OTHER;
    int64_t value = -1;
};

int64_t blocking_call(void* arg) {
    auto& call = *static_cast<OffloadCall*>(arg);
    require(!keel_current_carrier().hooks->is_coro, "blocking call ran on a virtual thread");
    call.entered.release();
    if (call.block) {
        require(call.release.try_acquire_for(4s), "blocking call was never released");
        std::this_thread::sleep_for(2ms);
    }
    return 42;
}

void submit_offload(void* arg) {
    auto& call = *static_cast<OffloadCall*>(arg);
    keel_carrier_set_switch_observer(before_park, &call.parking);
    if (call.pool) {
        call.result = keel_offload_pool_run(call.pool, blocking_call, &call, call.cancel, &call.value);
    } else {
        call.value = keel_ffi_offload_blocking(blocking_call, &call);
        call.result = KEEL_IO_OK;
    }
    keel_carrier_set_switch_observer(nullptr, nullptr);
    call.done.release();
}

void test_offload_saturation() {
    auto* pool = keel_offload_pool_create(2, 1);
    auto* sched = keel_local_sched_create(8);
    require(pool && sched, "offload test setup failed");
    keel_cancel_source_t running_cancel, queued_cancel;
    keel_cancel_source_init(&running_cancel);
    keel_cancel_source_init(&queued_cancel);
    OffloadCall first{pool, keel_cancel_source_token(&running_cancel), true};
    OffloadCall second{pool, nullptr, true};
    OffloadCall queued{pool, keel_cancel_source_token(&queued_cancel)};
    OffloadCall excess{pool};
    auto spawn = [&](OffloadCall& call) {
        require(keel_local_sched_spawn(sched, submit_offload, &call) == KEEL_SPAWN_OK,
                "could not spawn offload caller");
    };
    spawn(first);
    std::thread controller([&] {
        require(first.entered.try_acquire_for(2s), "first offload worker did not start");
        spawn(second);
        require(second.entered.try_acquire_for(2s), "second offload worker did not start");
        spawn(queued);
        require(queued.parking.try_acquire_for(2s), "offload did not enter the bounded queue");
        spawn(excess);
        require(excess.done.try_acquire_for(2s) && excess.result == KEEL_IO_WOULD_BLOCK,
                "full offload queue admitted excess work");
        std::binary_semaphore beat{0};
        require(keel_local_sched_spawn(sched, heartbeat, &beat) == KEEL_SPAWN_OK &&
                    beat.try_acquire_for(2s),
                "saturated pool stalled the virtual-thread worker");

        keel_cancel_source_cancel(&queued_cancel);
        require(queued.done.try_acquire_for(2s) && queued.result == KEEL_IO_CANCELED,
                "queued cancellation waited for a running job");
        keel_cancel_source_cancel(&running_cancel);
        require(!first.done.try_acquire(), "running cancellation released its argument early");
        first.release.release();
        second.release.release();
    });
    require(keel_local_sched_wait_idle(sched, keel_monotonic_now_ns() + 6 * second_ns),
            "offload scheduler did not drain");
    controller.join();
    require(first.result == KEEL_IO_CANCELED && first.value == -1,
            "running cancellation did not win after execution returned");
    require(second.result == KEEL_IO_OK && second.value == 42, "offload result was lost");
    require(!queued.entered.try_acquire() && !excess.entered.try_acquire(),
            "canceled or rejected work executed");
    keel_local_sched_destroy(sched);
    keel_offload_pool_destroy(pool);
}

void test_offload_shutdown() {
    auto* pool = keel_offload_pool_create(1, 1);
    require(pool, "shutdown pool creation failed");
    OffloadCall running{pool, nullptr, true};
    OffloadCall queued{pool};
    std::thread first(submit_offload, &running);
    require(running.entered.try_acquire_for(2s), "shutdown job did not start");
    std::thread second(submit_offload, &queued);
    require(queued.parking.try_acquire_for(2s), "shutdown job did not queue");
    std::binary_semaphore destroying{0};
    std::thread shutdown([&] {
        destroying.release();
        keel_offload_pool_destroy(pool);
    });
    require(destroying.try_acquire_for(2s), "shutdown did not start");
    running.release.release();
    shutdown.join();
    first.join();
    second.join();
    require(running.result == KEEL_IO_OK && queued.result == KEEL_IO_OK && queued.value == 42,
            "shutdown did not drain accepted jobs");
}

void test_legacy_offload() {
    OffloadCall raw{nullptr};
    auto thread = keel_os_thread_id();
    auto check_thread = [](void* arg) -> int64_t {
        return keel_os_thread_is_current(*static_cast<keel_os_thread_id_t*>(arg)) ? 42 : -1;
    };
    require(keel_ffi_offload_blocking(check_thread, &thread) == 42, "raw fallback switched threads");
    require(keel_ffi_offload_blocking(nullptr, nullptr) == 0, "null FFI legacy result changed");
    auto* sched = keel_local_sched_create(1);
    require(sched && keel_local_sched_spawn(sched, submit_offload, &raw) == KEEL_SPAWN_OK,
            "default pool test setup failed");
    require(keel_local_sched_wait_idle(sched, keel_monotonic_now_ns() + 2 * second_ns) &&
                raw.result == KEEL_IO_OK && raw.value == 42,
            "default pool did not execute FFI on a dedicated worker");
    keel_local_sched_destroy(sched);
}

}  // namespace

int main() {
    test_read_interleaving(false);
    test_read_interleaving(true);
    test_reactor_deadlines_and_cancel();
#if !defined(_WIN32)
    test_reactor_descriptor_reuse();
#endif
    test_offload_saturation();
    test_offload_shutdown();
    test_legacy_offload();
    return 0;
}
