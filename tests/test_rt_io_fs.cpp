#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_keel_abi.h"

#include <array>
#include <atomic>
#include <barrier>
#include <chrono>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <semaphore>
#include <string>
#include <string_view>
#include <thread>

#if defined(_WIN32)
#include <winioctl.h>
#else
#include <csignal>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

extern "C" void* keel_arena_create(int64_t capacity);
extern "C" void keel_arena_destroy(void* arena);

namespace {

using namespace std::chrono_literals;
constexpr uint64_t second_ns = 1'000'000'000;
constexpr std::string_view reactor_payload = "reactor payload";

void require(bool check, const char* message) {
    if (check) return;
    std::fprintf(stderr, "%s\n", message);
    std::abort();
}

void test_attenuation_cap() {
    const auto ambient = keel_cap_current();
    keel_domain_t domain;
    keel_domain_boot_with_cap(&domain, 1, 0, 1, {KEEL_CAP_FS_READ | KEEL_CAP_FS_WRITE});
    auto** frame_slot = keel_current_frame_slot();
    auto* saved_frame = *frame_slot;
    auto frame = *saved_frame;
    frame.domain = &domain;
    *frame_slot = &frame;

    auto creation = keel_cap_push_attenuated({KEEL_CAP_FS_READ | KEEL_CAP_NET_EGRESS});
    auto captured = keel_cap_snapshot();
    require(captured.mask == KEEL_CAP_FS_READ, "capture is bounded by the domain and creation scope");
    keel_cap_pop(creation);

    keel_cap_scope_t invocation;
    keel_cap_scope_push(&invocation, captured);
    auto nested = keel_cap_push_attenuated({UINT64_MAX});
    require(keel_cap_require(KEEL_CAP_FS_READ) && !keel_cap_require(KEEL_CAP_FS_WRITE),
            "a nested scope cannot restore removed rights");
    keel_cap_pop(nested);
    keel_cap_scope_pop(&invocation);

    auto caller = keel_cap_push_attenuated({KEEL_CAP_FS_WRITE});
    require(keel_cap_intersect(captured, keel_cap_current()).mask == 0,
            "invocation intersects the closure cap and caller cap");
    keel_trap_info_t trap{};
    require(!keel_rt_isolate_call(+[](void* arg) -> int64_t {
        auto cap = *static_cast<keel_attenuation_cap_t*>(arg);
        keel_cap_push_attenuated(cap);
        require(keel_cap_current().mask == 0, "invocation sees the intersection");
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "attenuated closure trap");
        return 0;
    }, &captured, nullptr, nullptr, nullptr, &trap) && trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC,
            "trap unwinds the closure scope");
    require(keel_cap_current().mask == KEEL_CAP_FS_WRITE, "unwind restores caller capability");
    keel_cap_pop(caller);

    *frame_slot = saved_frame;
    require(keel_cap_current().mask == ambient.mask, "leaving domain restores ambient capability");
}

void test_hierarchical_budget() {
    constexpr size_t worker_count = 16;
    constexpr int64_t charge = 3;
    constexpr int64_t root_limit = 22;
    constexpr unsigned rounds = 32;
    keel_domain_t domain;
    keel_domain_boot(&domain, 1, root_limit, 1);
    keel_budget_ledger_t group;
    keel_budget_ledger_init(&group, &domain.budget_ledger, 100);
    std::array<keel_budget_ledger_t, worker_count> children;
    std::array<std::thread, worker_count> workers;
    std::atomic<int64_t> granted{0};
    std::barrier phase(static_cast<std::ptrdiff_t>(worker_count + 1));
    for (size_t i = 0; i < worker_count; ++i) {
        keel_budget_ledger_init(&children[i], &group, charge);
        workers[i] = std::thread([&, i] {
            auto* child = &children[i];
            for (unsigned round = 0; round < rounds; ++round) {
                phase.arrive_and_wait();
                bool charged = keel_budget_ledger_try_charge(child, charge);
                if (charged) {
                    require(granted.fetch_add(charge) + charge <= root_limit, "root never oversubscribed");
                }
                require(keel_budget_ledger_used(child) == (charged ? charge : 0),
                        "failed ancestor admission rolls back the child reservation");
                phase.arrive_and_wait();
                phase.arrive_and_wait();
                if (charged) require(keel_budget_ledger_release(child, charge), "release exact child charge");
                phase.arrive_and_wait();
            }
        });
    }
    for (unsigned round = 0; round < rounds; ++round) {
        granted = 0;
        phase.arrive_and_wait();
        phase.arrive_and_wait();
        require(granted == 21 && keel_budget_ledger_used(&group) == 21 && keel_domain_budget_used(&domain) == 21,
                "ancestors account for exactly the successful reservations");
        require(keel_budget_ledger_remaining(&group) == 1, "remaining capacity observes the root ceiling");
        require(!keel_budget_ledger_release(&group, 1), "parent cannot release a child's allocation");
        phase.arrive_and_wait();
        phase.arrive_and_wait();
        require(keel_budget_ledger_used(&group) == 0 && keel_domain_budget_used(&domain) == 0,
                "release restores exact ancestor accounting");
    }
    for (auto& worker : workers) worker.join();

    keel_task_scope_t legacy;
    keel_task_scope_init(&legacy, &domain, 0, 0, root_limit);
    require(keel_task_budget_charge(&legacy, root_limit), "legacy TaskScope charges the same root");
    require(!keel_budget_ledger_try_charge(&children[0], 1), "legacy charges limit descendant allocations");
    require(keel_task_budget_release(&legacy, root_limit) && keel_domain_budget_used(&domain) == 0,
            "legacy release restores root capacity");
    keel_domain_shutdown(&domain);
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

void write_payload(intptr_t fd, std::string_view payload) {
    while (!payload.empty()) {
#if defined(_WIN32)
        auto n = send(static_cast<SOCKET>(fd), payload.data(), static_cast<int>(payload.size()), 0);
#else
        auto n = write(static_cast<int>(fd), payload.data(), payload.size());
#endif
        require(n > 0, "endpoint write failed");
        payload.remove_prefix(static_cast<size_t>(n));
    }
}

void read_payload(intptr_t fd) {
    std::array<char, reactor_payload.size()> bytes{};
    size_t read = 0;
    while (read < bytes.size()) {
#if defined(_WIN32)
        auto n = recv(static_cast<SOCKET>(fd), bytes.data() + read,
                      static_cast<int>(bytes.size() - read), 0);
#else
        auto n = ::read(static_cast<int>(fd), bytes.data() + read, bytes.size() - read);
#endif
        require(n > 0, "endpoint read failed");
        read += static_cast<size_t>(n);
    }
    require(std::string_view(bytes.data(), bytes.size()) == reactor_payload, "incorrect payload");
}

void before_park(void* arg, keel_switch_stage_t stage) {
    if (stage == KEEL_SWITCH_BEFORE_PARK) static_cast<std::binary_semaphore*>(arg)->release();
}

struct ReadWait {
    keel_reactor_t* reactor;
    intptr_t fd;
    keel_cancel_state_t* cancel = nullptr;
    std::binary_semaphore parking{0};
    std::binary_semaphore readable{0};
    std::binary_semaphore done{0};
    keel_io_err_t result = KEEL_IO_OTHER;
};

void wait_for_read(void* arg) {
    auto& wait = *static_cast<ReadWait*>(arg);
    keel_carrier_set_switch_observer(before_park, &wait.parking);
    wait.result = keel_reactor_wait_fd(wait.reactor, wait.fd, KEEL_REACTOR_READ,
                                      wait.cancel, keel_monotonic_now_ns() + 4 * second_ns);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    if (wait.result == KEEL_IO_OK) {
        wait.readable.release();
        read_payload(wait.fd);
    }
    wait.done.release();
}

void heartbeat(void* arg) {
    static_cast<std::binary_semaphore*>(arg)->release();
}

void signal_first_park(void* arg, keel_switch_stage_t stage) {
    if (stage != KEEL_SWITCH_BEFORE_PARK) return;
    keel_carrier_set_switch_observer(nullptr, nullptr);
    static_cast<std::binary_semaphore*>(arg)->release();
}

void test_socket_reactor(size_t workers) {
    struct Transfer {
        int64_t listener;
        int64_t client = -1;
        int64_t server = -1;
        std::string payload{};
        std::binary_semaphore accepting{0}, receiving{0}, sending{0};
    } state{keel_tcp_listen_loopback(0)};
    require(state.listener >= 0, "listen on loopback TCP");
#if !defined(_WIN32)
    require((fcntl(static_cast<int>(state.listener), F_GETFL) & O_NONBLOCK) != 0,
            "listener is nonblocking");
#endif
    const auto port = keel_tcp_local_port(state.listener);
    require(port > 0, "TCP listener has an ephemeral port");
    for (size_t i = 0; i < 2 * 1024 * 1024; ++i) {
        state.payload.push_back(static_cast<char>('a' + i % 26));
    }
    auto* sched = keel_ws_sched_create(workers, 8);
    require(sched, "create TCP test scheduler");
    auto wait_idle = [&] {
        require(keel_ws_sched_wait_idle(sched, keel_monotonic_now_ns() + 5 * second_ns),
                "socket test scheduler did not drain");
    };
    auto server = [](void* context) {
        auto& test = *static_cast<Transfer*>(context);
        keel_carrier_set_switch_observer(signal_first_park, &test.accepting);
        test.server = keel_tcp_accept(test.listener);
        require(test.server >= 0, "accept a TCP connection");
        keel_carrier_set_switch_observer(signal_first_park, &test.receiving);
        auto* text = keel_tcp_recv_str(test.server, 128);
        require(std::string_view(text) == "ready", "read from the accepted stream");
        std::free(const_cast<char*>(text));
    };
    require(keel_ws_sched_spawn(sched, server, &state) == KEEL_SPAWN_OK &&
                state.accepting.try_acquire_for(2s), "TCP accept parks its virtual thread");
    state.client = keel_tcp_connect_loopback(port);
    require(state.client >= 0 && state.receiving.try_acquire_for(2s),
            "TCP receive parks its virtual thread");
    require(keel_tcp_send_str(state.client, "ready") == 5, "send initial TCP message");
    wait_idle();

    const int socket_buffer = 16 * 1024;
#if defined(_WIN32)
    auto client = static_cast<SOCKET>(state.client);
#else
    auto client = static_cast<int>(state.client);
#endif
    require(setsockopt(client, SOL_SOCKET, SO_SNDBUF,
                       reinterpret_cast<const char*>(&socket_buffer), sizeof(socket_buffer)) == 0,
            "constrain TCP send buffer for a parked writer");
    auto writer = [](void* context) {
        auto& test = *static_cast<Transfer*>(context);
        keel_carrier_set_switch_observer(signal_first_park, &test.sending);
        require(keel_tcp_send_str(test.client, test.payload.c_str()) ==
                    static_cast<int64_t>(test.payload.size()),
                "send loops over partial writes");
    };
    auto reader = [](void* context) {
        auto& test = *static_cast<Transfer*>(context);
        size_t received = 0, largest = 0;
        while (received < test.payload.size()) {
            auto* chunk = keel_tcp_recv_str(test.server, 256 * 1024);
            const std::string_view data(chunk);
            require(!data.empty() && std::string_view(test.payload).substr(received, data.size()) == data,
                    "TCP receives the exact bytes in order");
            if (data.size() > largest) largest = data.size();
            received += data.size();
            std::free(const_cast<char*>(chunk));
        }
        require(largest > 4096, "TCP receive has no legacy 4096-byte cap");
    };
    require(keel_ws_sched_spawn(sched, writer, &state) == KEEL_SPAWN_OK &&
                state.sending.try_acquire_for(2s), "TCP send parks under backpressure");
    require(keel_ws_sched_spawn(sched, reader, &state) == KEEL_SPAWN_OK,
            "schedule receiver while TCP writer is parked");
    wait_idle();
    keel_tcp_close(state.server);
    keel_tcp_close(state.client);
    keel_tcp_close(state.listener);
    keel_ws_sched_destroy(sched);
}

void test_udp_reactor() {
    struct Receive {
        int64_t fd;
        std::binary_semaphore parking{0};
    } receiver{keel_udp_bind_loopback(0)};
    auto sender = keel_udp_bind_loopback(0);
    const auto port = keel_udp_local_port(receiver.fd);
    require(receiver.fd >= 0 && sender >= 0 && port > 0, "bind loopback UDP sockets");
    auto* sched = keel_ws_sched_create(1, 4);
    require(sched, "create UDP test scheduler");
    auto read = [](void* arg) {
        auto& receive = *static_cast<Receive*>(arg);
        keel_carrier_set_switch_observer(signal_first_park, &receive.parking);
        auto* first = keel_udp_recv_from(receive.fd, 2048);
        auto* second = keel_udp_recv_from(receive.fd, 2048);
        require(std::string_view(first) == "datagram" && std::string_view(second) == "second",
                "UDP preserves loopback datagram boundaries");
        std::free(const_cast<char*>(first));
        std::free(const_cast<char*>(second));
    };
    require(keel_ws_sched_spawn(sched, read, &receiver) == KEEL_SPAWN_OK &&
                receiver.parking.try_acquire_for(2s), "UDP receive parks its virtual thread");
    require(keel_udp_send_to_loopback(sender, port, "datagram", 8) == 8 &&
                keel_udp_send_to_loopback(sender, port, "second", 6) == 6,
            "send two loopback UDP datagrams");
    require(keel_ws_sched_wait_idle(sched, keel_monotonic_now_ns() + 5 * second_ns),
            "UDP test scheduler did not drain");
    keel_ws_sched_destroy(sched);
    keel_udp_close(sender);
    keel_udp_close(receiver.fd);
}

void test_http_keep_alive() {
    constexpr int exchanges = 2000;
    static constexpr std::string_view request = "GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n";
    static constexpr std::string_view response =
        "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\nok";
    struct Exchange {
        int64_t listener;
        std::string large_request;
        std::string pipeline;
    } test{keel_tcp_listen_loopback(0), {}, {}};
    const std::string body(72 * 1024, 'x');
    test.large_request = "POST /echo HTTP/1.1\r\nHost: localhost\r\ncOnTeNt-LeNgTh:\t" +
                         std::to_string(body.size()) + " \r\n\r\n" + body;
    test.pipeline = test.large_request + std::string(request);
    require(test.listener >= 0, "listen for persistent HTTP");
    const auto baseline = keel_global_chunk_pool_stats().checked_out;
    auto* sched = keel_ws_sched_create(1, 4);
    require(sched, "create one-worker HTTP scheduler");
    auto server = [](void* arg) {
        auto& state = *static_cast<Exchange*>(arg);
        auto stream = keel_tcp_accept(state.listener);
        require(stream >= 0, "accept one persistent HTTP stream");
        for (int i = 0; i < exchanges + 2; ++i) {
            auto* arena = keel_chunk_mgr_create(128 * 1024);
            require(arena, "create per-exchange HTTP arena");
            keel_mem_push(arena);
            auto* wire = keel_tcp_recv_http(stream, 128 * 1024);
            const std::string_view expected = i == exchanges
                ? std::string_view(state.large_request) : request;
            require(wire && std::string_view(wire) == expected &&
                        keel_chunk_validate({const_cast<char*>(wire), arena->generation}),
                    "HTTP receives exactly one complete message in its scoped arena");
            require(keel_tcp_send_str(stream, response.data()) ==
                        static_cast<int64_t>(response.size()), "send response on the same connection");
            keel_mem_pop();
            keel_chunk_mgr_dispose(arena);
        }
        auto* eof = keel_tcp_recv_http(stream, 128 * 1024);
        require(eof && *eof == '\0', "persistent HTTP reports clean EOF between messages");
        keel_tcp_close(stream);
    };
    auto client = [](void* arg) {
        auto& state = *static_cast<Exchange*>(arg);
        auto stream = keel_tcp_connect_loopback(keel_tcp_local_port(state.listener));
        require(stream >= 0, "connect persistent HTTP client");
        auto receive = [stream] {
            auto* wire = keel_tcp_recv_http(stream, 128 * 1024);
            require(wire && std::string_view(wire) == response,
                    "persistent response returns at Content-Length without peer EOF");
            std::free(const_cast<char*>(wire));
        };
        for (int i = 0; i < exchanges; ++i) {
            require(keel_tcp_send_str(stream, request.data()) ==
                        static_cast<int64_t>(request.size()), "send keep-alive request");
            receive();
        }
        require(keel_tcp_send_str(stream, state.pipeline.c_str()) ==
                    static_cast<int64_t>(state.pipeline.size()), "send pipelined HTTP requests");
        receive();
        receive();
        keel_tcp_close(stream);
    };
    require(keel_ws_sched_spawn(sched, server, &test) == KEEL_SPAWN_OK &&
                keel_ws_sched_spawn(sched, client, &test) == KEEL_SPAWN_OK &&
                keel_ws_sched_wait_idle(sched, keel_monotonic_now_ns() + 15 * second_ns),
            "thousands of HTTP exchanges complete on one socket and one worker");
    keel_ws_sched_destroy(sched);
    keel_tcp_close(test.listener);
    require(keel_global_chunk_pool_stats().checked_out == baseline,
            "persistent HTTP releases every per-exchange arena");
}

void test_http_incomplete_message() {
    const auto listener = keel_tcp_listen_loopback(0);
    const auto client = keel_tcp_connect_loopback(keel_tcp_local_port(listener));
    const auto server = keel_tcp_accept(listener);
    require(client >= 0 && server >= 0, "open HTTP stream to test truncated body");
    const char* partial = "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 4\r\n\r\nab";
    require(keel_tcp_send_str(client, partial) == static_cast<int64_t>(std::strlen(partial)),
            "send a truncated HTTP body");
    keel_tcp_close(client);
    require(!keel_tcp_recv_http(server, 4096), "truncated HTTP body is distinct from clean EOF");
    keel_tcp_close(server);
    keel_tcp_close(listener);
}

struct HttpPair {
    int64_t client;
    int64_t conn;
};

HttpPair open_http_pair(int64_t listener) {
    const auto client = keel_tcp_connect_loopback(keel_tcp_local_port(listener));
    const auto server = keel_tcp_accept(listener);
    require(client >= 0 && server >= 0, "open loopback HTTP pair");
    const auto conn = keel_http_conn_create(server);
    require(conn, "adopt loopback HTTP connection");
    return {client, conn};
}

void send_http(int64_t fd, std::string_view bytes) {
    require(keel_tcp_send_bytes(fd, bytes.data(), static_cast<int64_t>(bytes.size())) ==
            static_cast<int64_t>(bytes.size()), "send complete HTTP bytes");
}

void expect_http(const char* wire, std::string_view expected) {
    require(wire && std::string_view(wire) == expected, "read exactly one expected HTTP message");
    std::free(const_cast<char*>(wire));
}

constexpr int64_t http_limit = 128 * 1024;
constexpr std::string_view http_get = "GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n";

void test_http_header_syntax() {
    constexpr std::string_view header = "X_Request_Id: 1";
    require(keel_http_header_kind(header.data(), 0, header.find(':'), header.size()) == 0,
            "classify header names with underscores as valid extension fields");
    const auto listener = keel_tcp_listen_loopback(0);
    require(listener >= 0, "listen for HTTP header syntax cases");
    const auto [client_fd, server] = open_http_pair(listener);
    const auto client = keel_http_conn_create(client_fd);
    require(client, "adopt HTTP client");
    const auto server_fd = keel_http_conn_fd(server);

    constexpr std::string_view request = "GET / HTTP/1.1\r\nHost: localhost\r\nX_Request_Id: 1\r\n\r\n";
    constexpr std::string_view response = "HTTP/1.1 200 OK\r\nX_Request_Id: 1\r\nContent-Length: 2\r\n\r\nok";
    send_http(client_fd, request);
    expect_http(keel_http_conn_recv_http(server, http_limit), request);
    send_http(server_fd, response);
    expect_http(keel_http_conn_recv_http_response(client, http_limit, 0), response);

    keel_http_conn_destroy(client);
    keel_http_conn_destroy(server);

    const auto reject_legacy = [listener](std::string_view message, bool response) {
        const auto [writer, reader] = open_http_pair(listener);
        send_http(writer, message);
        const auto fd = keel_http_conn_fd(reader);
        const char* wire = response ? keel_tcp_recv_http_response(fd, http_limit, 0)
                                    : keel_tcp_recv_http(fd, http_limit);
        require(!wire, "legacy HTTP framing rejects bare LF in its headers");
        keel_http_conn_destroy(reader);
        keel_tcp_close(writer);
    };
    reject_legacy("GET / HTTP/1.1\r\nHost: local\nhost\r\n\r\n", false);
    reject_legacy("HTTP/1.1 200 OK\r\nX_Request_Id: 1\n2\r\nContent-Length: 0\r\n\r\n", true);
    keel_tcp_close(listener);
}

void test_buffered_http_requests() {
    const auto listener = keel_tcp_listen_loopback(0);
    require(listener >= 0, "listen for buffered HTTP requests");
    auto [client, conn] = open_http_pair(listener);
    const std::string post = "POST /echo HTTP/1.1\r\nHost: localhost\r\nContent-Length: 4\r\n\r\ndata";
    const std::string burst = std::string(http_get) + post + std::string(http_get);
#if defined(_WIN32)
    auto sent = send(static_cast<SOCKET>(client), burst.data(), static_cast<int>(burst.size()), 0);
#else
    auto sent = send(static_cast<int>(client), burst.data(), burst.size(), 0);
#endif
    require(sent == static_cast<decltype(sent)>(burst.size()), "pipeline three requests in one send");
    for (std::string_view message : {http_get, std::string_view(post), http_get}) {
        expect_http(keel_http_conn_recv_http(conn, http_limit), message);
    }

    // Force separate read episodes, including inside the CRLF separator and body.
    std::thread fragments([&] {
        for (const char& byte : post) {
            send_http(client, std::string_view(&byte, 1));
            std::this_thread::sleep_for(250us);
        }
    });
    expect_http(keel_http_conn_recv_http(conn, http_limit), post);
    fragments.join();

    const std::string large_head = "GET /wide HTTP/1.1\r\nHost: localhost\r\nLong: " +
                                   std::string(19 * 1024, 'x') + "\r\n\r\n";
    const std::string body(72 * 1024, 'b');
    const std::string large_body = "POST /echo HTTP/1.1\r\nHost: localhost\r\ncOnTeNt-LeNgTh:\t" +
                                   std::to_string(body.size()) + " \r\n\r\n" + body;
    std::thread spill([&] {
        send_http(client, std::string(http_get) + large_head + large_body + std::string(http_get));
        keel_tcp_close(client);
    });
    auto* arena = keel_chunk_mgr_create(128 * 1024);
    require(arena, "create arena for buffered HTTP message");
    keel_mem_push(arena);
    const char* wire = keel_http_conn_recv_http(conn, http_limit);
    require(wire && wire == http_get && keel_chunk_validate({const_cast<char*>(wire), arena->generation}),
            "buffered HTTP returns arena-owned message strings");
    keel_mem_pop();
    keel_chunk_mgr_dispose(arena);
    expect_http(keel_http_conn_recv_http(conn, http_limit), large_head);
    expect_http(keel_http_conn_recv_http(conn, http_limit), large_body);
    expect_http(keel_http_conn_recv_http(conn, http_limit), http_get);
    const char* eof = keel_http_conn_recv_http(conn, http_limit);
    require(eof && !*eof, "buffered read reports clean EOF at a frame boundary");
    spill.join();
    keel_http_conn_destroy(conn);
    keel_tcp_close(listener);
}

void test_buffered_http_rejections() {
    const auto listener = keel_tcp_listen_loopback(0);
    require(listener >= 0, "listen for malformed HTTP cases");
    std::string header_nul = "GET / HTTP/1.1\r\nHost: local*host\r\n\r\n";
    header_nul[header_nul.find('*')] = '\0';
    std::string body_nul = "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1\r\n\r\n*";
    body_nul.back() = '\0';
    const std::string oversized_head =
        "GET / HTTP/1.1\r\nHost: localhost\r\nLong: " + std::string(32 * 1024, 'x') + "\r\n\r\n";
    const std::string_view invalid[]{
        "GET / HTTP/1.1\nHost: localhost\r\n\r\n",
        "GET / HTTP/1.1\r\nHost: local\nhost\r\n\r\n",
        "GET / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n",
        "GET / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding : chunked\r\n\r\n",
        "POST / HTTP/1.1\r\nContent-Length: 1\r\ncOnTeNt-LeNgTh: 1\r\n\r\na",
        "POST / HTTP/1.1\r\nContent-Length: 1, 1\r\n\r\na",
        "POST / HTTP/1.1\r\nContent-Length: -1\r\n\r\n",
        "POST / HTTP/1.1\r\nContent-Length: 18446744073709551616\r\n\r\n",
        "POST / HTTP/1.1\r\nContent-Length: 131072\r\n\r\n",
        "POST / HTTP/1.1\r\nContent-Length: 4\r\n\r\nabc",
        "GET / HTTP/1.1\r\nHost: localhost\r\n",
        header_nul, body_nul, oversized_head,
    };
    for (auto message : invalid) {
        const auto [client, conn] = open_http_pair(listener);
        send_http(client, message);
        keel_tcp_close(client);
        require(!keel_http_conn_recv_http(conn, http_limit),
                "malformed, incomplete or oversized frames return an error");
        keel_http_conn_destroy(conn);
    }
    const auto [client, conn] = open_http_pair(listener);
    send_http(client, http_get);
    require(!keel_http_conn_recv_http(conn, static_cast<int64_t>(http_get.size()) - 1),
            "message length includes the header");
    keel_http_conn_destroy(conn);
    keel_tcp_close(client);
    keel_tcp_close(listener);
}

void test_buffered_http_responses() {
    const auto listener = keel_tcp_listen_loopback(0);
    require(listener >= 0, "listen for buffered HTTP responses");
    auto [server, conn] = open_http_pair(listener);
    const std::string_view no_body[]{
        "HTTP/1.1 200 OK\r\nContent-Length: 999\r\n\r\n",
        "HTTP/1.1 100 Continue\r\n\r\n",
        "HTTP/1.1 204 No Content\r\n\r\n",
        "HTTP/1.1 205 Reset Content\r\nContent-Length: 0\r\n\r\n",
        "HTTP/1.1 304 Not Modified\r\nContent-Length: 500\r\n\r\n",
    };
    const std::string_view close_head = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n";
    std::string pipeline;
    for (auto response : no_body) pipeline += response;
    pipeline += close_head;
    pipeline += "close-delimited";
    send_http(server, pipeline);
    keel_tcp_close(server);
    for (size_t i = 0; i < std::size(no_body); ++i) {
        expect_http(keel_http_conn_recv_http_response(conn, http_limit, i == 0), no_body[i]);
    }
    expect_http(keel_http_conn_recv_http_response(conn, http_limit, 0), close_head);
    std::string close_body;
    for (;;) {
        const char* chunk = keel_http_conn_recv_chunk(conn, 5);
        require(chunk, "read close-delimited response chunk");
        if (!*chunk) break;
        require(std::strlen(chunk) <= 5, "buffered chunk respects its byte limit");
        close_body += chunk;
        std::free(const_cast<char*>(chunk));
    }
    require(close_body == "close-delimited", "close-delimited response drains buffered bytes before EOF");
    keel_http_conn_destroy(conn);

    auto [peer, writer] = open_http_pair(listener);
    const auto reader = keel_http_conn_create(peer);
    require(reader, "adopt HTTP response reader");
    const std::string oversized_type(32 * 1024, 'x');
    require(keel_http_conn_send_response(writer, 200, "OK", oversized_type.c_str(), "ok", 1) == -2,
            "oversized response header fails before writing bytes");
    const std::string_view small =
        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\nok";
    require(keel_http_conn_send_response(writer, 200, "OK", "text/plain", "ok", 1) ==
                static_cast<int64_t>(small.size()), "assemble and send keep-alive response");
    expect_http(keel_http_conn_recv_http_response(reader, http_limit, 0), small);

    keel_http_conn_set_request_flags(writer, 3);
    const auto head = small.substr(0, small.size() - 2);
    require(keel_http_conn_send_response(writer, 200, "OK", "text/plain", "ok", 1) ==
                static_cast<int64_t>(head.size()), "HEAD advertises length and sends no body");
    expect_http(keel_http_conn_recv_http_response(reader, http_limit, 1), head);
    keel_http_conn_set_request_flags(writer, 1);

    const std::string body(72 * 1024, 'z');
    const std::string large = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: " +
                              std::to_string(body.size()) + "\r\nConnection: close\r\n\r\n" + body;
    std::thread sender([&] {
        require(keel_http_conn_send_response(writer, 200, "OK", "text/plain", body.c_str(), 0) ==
                    static_cast<int64_t>(large.size()), "send large close response with complete body");
        keel_http_conn_destroy(writer);
    });
    expect_http(keel_http_conn_recv_http_response(reader, http_limit, 0), large);
    const char* eof = keel_http_conn_recv_http_response(reader, http_limit, 0);
    require(eof && !*eof, "closing writer ends the stream after its response");
    sender.join();
    keel_http_conn_destroy(reader);
    keel_tcp_close(listener);
}

void test_sharded_http_keep_alive() {
    constexpr int connections = 64;
    constexpr int exchanges = 64;
    static constexpr std::string_view ok_head =
        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: ";
    const auto listener = keel_tcp_listen_loopback(0);
    auto* scheduler = keel_ws_sched_create(4, 0);
    require(listener >= 0 && scheduler, "create 64-connection HTTP workload");
    auto* reactor = keel_default_reactor();
    require(reactor && keel_default_reactor() == reactor, "default reactor has a stable handle");

    struct Peer { int64_t conn; keel_completion_t* start; };
    keel_completion_t start;
    keel_completion_init(&start);
    std::array<Peer, connections> clients;
    std::array<int64_t, connections> servers;
    for (int i = 0; i < connections; ++i) {
        auto [fd, server] = open_http_pair(listener);
        servers[i] = server;
        clients[i] = {keel_http_conn_create(fd), &start};
        require(clients[i].conn, "adopt keep-alive client");
        require(keel_ws_sched_spawn(scheduler, [](void* arg) {
            const auto conn = *static_cast<const int64_t*>(arg);
            for (int j = 0; j < exchanges; ++j) {
                expect_http(keel_http_conn_recv_http(conn, http_limit), http_get);
                require(keel_http_conn_send_response(conn, 200, "OK", "text/plain", "ok",
                                                     j + 1 < exchanges) > 0,
                        "send concurrent keep-alive reply");
            }
            keel_http_conn_destroy(conn);
        }, &servers[i]) == KEEL_SPAWN_OK, "spawn keep-alive server");
        require(keel_ws_sched_spawn(scheduler, [](void* arg) {
            const auto& peer = *static_cast<Peer*>(arg);
            require(keel_completion_wait(peer.start, nullptr, 0) == KEEL_WAIT_OK,
                    "start all keep-alive clients together");
            const auto fd = keel_http_conn_fd(peer.conn);
            const auto keep = std::string(ok_head) + "keep-alive\r\n\r\nok";
            const auto last = std::string(ok_head) + "close\r\n\r\nok";
            for (int j = 0; j < exchanges; ++j) {
                send_http(fd, http_get);
                expect_http(keel_http_conn_recv_http_response(peer.conn, http_limit, 0),
                            j + 1 < exchanges ? keep : last);
            }
            const char* eof = keel_http_conn_recv_http_response(peer.conn, http_limit, 0);
            require(eof && !*eof, "final keep-alive response is followed by EOF");
            keel_http_conn_destroy(peer.conn);
        }, &clients[i]) == KEEL_SPAWN_OK, "spawn keep-alive client");
    }
    keel_completion_signal(&start);
    require(keel_ws_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 15 * second_ns),
            "all 64 persistent HTTP connections finish every exchange");
    keel_ws_sched_destroy(scheduler);
    keel_tcp_close(listener);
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
        require(!reader.readable.try_acquire(), "reader woke without input");
        write_payload(pair.writer, reactor_payload);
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

void test_reactor_watch_rehash_stress() {
    constexpr size_t watch_count = 160;
    struct Watch {
        IoPair pair;
        ReadWait wait{nullptr, -1};
    };
    auto* reactor = keel_reactor_create();
    require(reactor, "create rehash stress reactor");
    auto* sched = keel_ws_sched_create(4, 0);
    require(sched, "create rehash stress scheduler");
    std::array<Watch, watch_count> watches{};
    for (auto& watch : watches) {
        watch.pair = make_io_pair();
        watch.wait.reactor = reactor;
        watch.wait.fd = watch.pair.reader;
        require(keel_ws_sched_spawn(sched, wait_for_read, &watch.wait) == KEEL_SPAWN_OK,
                "spawn rehash stress reader");
    }
    for (auto& watch : watches) {
        require(watch.wait.parking.try_acquire_for(2s),
                "rehash stress reader did not park");
    }
    for (auto& watch : watches) write_payload(watch.pair.writer, reactor_payload);
    require(keel_ws_sched_wait_idle(sched, keel_monotonic_now_ns() + 5 * second_ns),
            "rehash stress scheduler did not drain");
    for (auto& watch : watches) {
        require(watch.wait.done.try_acquire() && watch.wait.result == KEEL_IO_OK,
                "rehashed watch was stranded or completed incorrectly");
        require(keel_reactor_close_fd(reactor, watch.pair.reader) == KEEL_IO_OK &&
                    keel_reactor_close_fd(reactor, watch.pair.writer) == KEEL_IO_OK,
                "close rehash stress pipe");
    }
    keel_ws_sched_destroy(sched);
    keel_reactor_destroy(reactor);
}

struct AsyncWatch {
    std::atomic<int> calls{0};
    keel_io_err_t result = KEEL_IO_OTHER;
    std::binary_semaphore done{0};
};

void async_watch_cb(void* ctx, keel_io_err_t status) {
    auto* watch = static_cast<AsyncWatch*>(ctx);
    watch->result = status;
    watch->calls.fetch_add(1, std::memory_order_relaxed);
    watch->done.release();
}

struct OrderedClose {
    std::binary_semaphore* older_done;
    std::atomic<bool> saw_older{false};
    std::atomic<int> calls{0};
    keel_io_err_t result = KEEL_IO_OTHER;
};

void ordered_close_cb(void* ctx, keel_io_err_t status) {
    auto* close = static_cast<OrderedClose*>(ctx);
    close->saw_older.store(close->older_done->try_acquire_for(2s),
                           std::memory_order_release);
    close->result = status;
    close->calls.fetch_add(1, std::memory_order_relaxed);
}

void test_reactor_close_wake_order() {
    auto* reactor = keel_reactor_create();
    require(reactor, "create ordered close reactor");
    auto pair = make_io_pair();
    ReadWait older{reactor, pair.reader};
    std::thread waiter(wait_for_read, &older);
    require(older.parking.try_acquire_for(2s), "older close waiter did not park");

    OrderedClose ordered{&older.done};
    require(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, 0,
                                       ordered_close_cb, &ordered) == KEEL_IO_OK,
            "ordered close watch registration failed");
    require(keel_reactor_close_fd(reactor, pair.reader) == KEEL_IO_OK,
            "ordered close did not retire its descriptor");
    waiter.join();
    require(ordered.saw_older.load(std::memory_order_acquire) &&
                ordered.calls.load(std::memory_order_relaxed) == 1 &&
                ordered.result == KEEL_IO_CLOSED && older.result == KEEL_IO_CLOSED,
            "close published a newer callback before the older waiter");
    require(keel_reactor_close_fd(reactor, pair.writer) == KEEL_IO_OK,
            "ordered close writer cleanup failed");
    keel_reactor_destroy(reactor);
}

void test_reactor_async_watch() {
    auto* reactor = keel_reactor_create();
    require(reactor, "create async watch reactor");
    auto pair = make_io_pair();

    AsyncWatch readable;
    require(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, 0,
                                       async_watch_cb, &readable) == KEEL_IO_OK,
            "async watch registration failed");
    write_payload(pair.writer, reactor_payload);
    require(readable.done.try_acquire_for(2s) && readable.result == KEEL_IO_OK &&
                readable.calls.load() == 1,
            "async watch did not report readiness exactly once");
    AsyncWatch still_readable;
    require(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, 0,
                                       async_watch_cb, &still_readable) == KEEL_IO_OK &&
                still_readable.done.try_acquire_for(2s) && still_readable.result == KEEL_IO_OK &&
                still_readable.calls.load() == 1,
            "rearming a watch failed to observe unread data");
    read_payload(pair.reader);
#if defined(__APPLE__)
    AsyncWatch invalid;
    require(keel_reactor_watch_fd_async(reactor, INT_MAX, KEEL_REACTOR_READ | KEEL_REACTOR_WRITE, 0,
                                       async_watch_cb, &invalid) == KEEL_IO_OK &&
                invalid.done.try_acquire_for(2s) && invalid.result == KEEL_IO_CLOSED &&
                invalid.calls.load() == 1,
            "kqueue did not deliver the failed registration to its waiter");
#endif

    AsyncWatch timeout;
    require(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ,
                                       keel_monotonic_now_ns() + 20'000'000,
                                       async_watch_cb, &timeout) == KEEL_IO_OK,
            "async deadline watch registration failed");
    require(!timeout.done.try_acquire_for(5ms), "async watch fired before its deadline");
    require(timeout.done.try_acquire_for(2s) && timeout.result == KEEL_IO_WOULD_BLOCK &&
                timeout.calls.load() == 1,
            "async watch deadline did not report a single timeout");

    AsyncWatch closed;
    require(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, 0,
                                       async_watch_cb, &closed) == KEEL_IO_OK,
            "async close watch registration failed");
    require(keel_reactor_close_fd(reactor, pair.reader) == KEEL_IO_OK,
            "async close watch could not retire its descriptor");
    require(closed.done.try_acquire_for(2s) && closed.result == KEEL_IO_CLOSED &&
                closed.calls.load() == 1,
            "async watch did not observe descriptor closure");
    require(keel_reactor_close_fd(reactor, pair.writer) == KEEL_IO_OK,
            "async watch writer close failed");

    auto drained_pair = make_io_pair();
    AsyncWatch drained;
    require(keel_reactor_watch_fd_async(reactor, drained_pair.reader, KEEL_REACTOR_READ, 0,
                                       async_watch_cb, &drained) == KEEL_IO_OK,
            "async drain watch registration failed");
    // Keep the writer open so EOF cannot complete the watch before shutdown.
    keel_reactor_destroy(reactor);
    require(drained.calls.load() == 1 && drained.result == KEEL_IO_CLOSED,
            "reactor destroy leaked an async watch callback");
#if defined(_WIN32)
    require(closesocket(static_cast<SOCKET>(drained_pair.reader)) == 0, "async drain reader close failed");
    require(closesocket(static_cast<SOCKET>(drained_pair.writer)) == 0, "async drain writer close failed");
#else
    require(close(static_cast<int>(drained_pair.reader)) == 0, "async drain reader close failed");
    require(close(static_cast<int>(drained_pair.writer)) == 0, "async drain writer close failed");
#endif
}

#if defined(_WIN32)
void test_reactor_socket_close_during_poll(keel_reactor_t* reactor) {
    require(reactor, "create Windows socket reactor");
    auto survivor = make_io_pair();
    ReadWait live{reactor, survivor.reader};
    std::thread unaffected(wait_for_read, &live);
    require(live.parking.try_acquire_for(2s), "unrelated socket watch did not park");
    for (int i = 0; i < 24; ++i) {
        auto pair = make_io_pair();
        ReadWait closing{reactor, pair.reader};
        std::thread waiter(wait_for_read, &closing);
        require(closing.parking.try_acquire_for(2s) &&
                    keel_reactor_sleep_ns(reactor, 1'000'000, nullptr) == KEEL_IO_OK,
                "socket watcher did not enter a poll cycle");
        require(keel_reactor_close_fd(reactor, pair.reader) == KEEL_IO_OK,
                "driver did not acknowledge watched socket close");
        char byte;
        DWORD timeout_ms = 2000;
        require(setsockopt(static_cast<SOCKET>(pair.writer), SOL_SOCKET, SO_RCVTIMEO,
                           reinterpret_cast<const char*>(&timeout_ms), sizeof(timeout_ms)) == 0 &&
                    recv(static_cast<SOCKET>(pair.writer), &byte, 1, 0) == 0,
                "watched socket is already closed when close returns");
        waiter.join();
        require(closing.result == KEEL_IO_CLOSED &&
                    keel_reactor_close_fd(reactor, pair.writer) == KEEL_IO_OK,
                "retired watch did not observe the close");
    }
    write_payload(survivor.writer, reactor_payload);
    unaffected.join();
    require(live.result == KEEL_IO_OK, "closing watched sockets interrupted unrelated readiness");
    require(keel_reactor_close_fd(reactor, survivor.reader) == KEEL_IO_OK &&
                keel_reactor_close_fd(reactor, survivor.writer) == KEEL_IO_OK, "socket cleanup failed");
}
#else
void test_reactor_descriptor_reuse(keel_reactor_t* reactor) {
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
    write_payload(old_pair.writer, "stale payload");
    require(!current.readable.try_acquire_for(20ms), "old pipe woke the replacement descriptor");
    write_payload(replacement.writer, reactor_payload);
    require(current.done.try_acquire_for(2s), "replacement readiness was lost");
    renewed.join();
    require(current.result == KEEL_IO_OK, "replacement reader failed");
    require(keel_reactor_close_fd(reactor, reused_fd) == KEEL_IO_OK, "replacement close failed");
    require(close(old_alias) == 0 && close(static_cast<int>(old_pair.writer)) == 0 &&
                close(static_cast<int>(replacement.reader)) == 0 &&
                close(static_cast<int>(replacement.writer)) == 0,
            "pipe cleanup failed");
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

void test_offload_deadlines() {
    auto* pool = keel_offload_pool_create(1, 1);
    auto* sched = keel_local_sched_create(2);
    require(pool && sched, "create offload deadline fixture");
    keel_cancel_state_t expired;
    keel_cancel_init(&expired, nullptr, 1);
    OffloadCall rejected{pool, &expired};
    submit_offload(&rejected);
    require(rejected.result == KEEL_IO_WOULD_BLOCK && rejected.value == -1 &&
                !rejected.entered.try_acquire(), "expired offload was rejected without calling its function");

    keel_cancel_state_t running_deadline, queued_deadline;
    auto now = keel_monotonic_now_ns();
    keel_cancel_init(&running_deadline, nullptr, now + second_ns / 5);
    keel_cancel_init(&queued_deadline, nullptr, now + second_ns / 3);
    OffloadCall running{pool, &running_deadline, true};
    OffloadCall queued{pool, &queued_deadline};
    require(keel_local_sched_spawn(sched, submit_offload, &running) == KEEL_SPAWN_OK,
            "spawn the offload that occupies the only worker");
    std::thread controller([&] {
        require(running.entered.try_acquire_for(2s), "timed running call did not start");
        require(keel_local_sched_spawn(sched, submit_offload, &queued) == KEEL_SPAWN_OK &&
                    queued.parking.try_acquire_for(2s), "timed call did not enter the queue");
        require(queued.done.try_acquire_for(2s) && queued.result == KEEL_IO_WOULD_BLOCK &&
                    queued.value == -1, "queued deadline releases the caller before the worker");
        require(!queued.entered.try_acquire() && !running.done.try_acquire(),
                "expired queued work stays unstarted and running work retains its argument");
        running.release.release();
    });
    require(keel_local_sched_wait_idle(sched, keel_monotonic_now_ns() + 4 * second_ns),
            "timed offload callers did not drain");
    controller.join();
    require(running.result == KEEL_IO_WOULD_BLOCK && running.value == -1,
            "running work reports expiration after the worker returns");
    keel_local_sched_destroy(sched);
    keel_offload_pool_destroy(pool);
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

void test_single_carrier_destroy() {
    auto* sched = keel_local_sched_create(3);
    require(sched, "create single-carrier LocalTaskMgr");
    for (bool offload : {false, true}) {
        auto* reactor = offload ? nullptr : keel_reactor_create();
        auto* pool = offload ? keel_offload_pool_create(1, 1) : nullptr;
        require(reactor || pool, "create I/O service for single-carrier shutdown");
        ReadWait sleeper{reactor, -1};
        OffloadCall call{pool, nullptr, true};
        std::binary_semaphore destroyed{0};
        auto sleep_task = [](void* arg) {
            auto& wait = *static_cast<ReadWait*>(arg);
            keel_carrier_set_switch_observer(before_park, &wait.parking);
            wait.result = keel_reactor_sleep_ns(wait.reactor, 10 * second_ns, nullptr);
            keel_carrier_set_switch_observer(nullptr, nullptr);
        };
        auto destroy_task = [](void* arg) {
            auto& task = *static_cast<OffloadCall*>(arg);
            require(task.parking.try_acquire(), "offload caller parked before destroy");
            keel_offload_pool_destroy(task.pool);
            require(task.done.try_acquire() && task.result == KEEL_IO_OK && task.value == 42,
                    "pool destroy drains the caller on the same carrier");
        };
        auto reactor_destroy_task = [](void* arg) {
            auto& wait = *static_cast<ReadWait*>(arg);
            require(wait.parking.try_acquire(), "reactor caller parked before destroy");
            keel_reactor_destroy(wait.reactor);
            require(wait.result == KEEL_IO_CLOSED, "reactor destroy drains the caller on the same carrier");
        };
        require(keel_local_sched_spawn(sched, offload ? submit_offload : +sleep_task,
                                      offload ? static_cast<void*>(&call) : &sleeper) == KEEL_SPAWN_OK &&
                    keel_local_sched_spawn(sched, offload ? +destroy_task : +reactor_destroy_task,
                                          offload ? static_cast<void*>(&call) : &sleeper) == KEEL_SPAWN_OK,
                "queue the I/O waiter and its destroyer on one carrier");
        if (offload) {
            require(keel_local_sched_spawn(sched, heartbeat, &call.release) == KEEL_SPAWN_OK,
                    "queue the task that releases the offload worker");
        }
        std::thread watchdog([&] {
            require(destroyed.try_acquire_for(5s), "service destruction blocked the only carrier");
        });
        require(keel_local_sched_wait_idle(sched, keel_monotonic_now_ns() + 4 * second_ns),
                "I/O shutdown tasks drain on one carrier");
        destroyed.release();
        watchdog.join();
    }
    keel_local_sched_destroy(sched);
}

namespace fs = std::filesystem;

keel_path_view_t path_view(std::string_view value) {
    return {value.data(), value.size()};
}

std::string path_utf8(const fs::path& path) {
    auto bytes = path.u8string();
    return {bytes.begin(), bytes.end()};
}

struct FsFixture {
    fs::path scratch;
    fs::path root;
    fs::path outside;
    keel_osfs_t os{};

    FsFixture() {
        auto base = fs::current_path() / (".keel-iofs-" + std::to_string(keel_monotonic_now_ns()));
        for (int attempt = 0; attempt < 32; ++attempt) {
            scratch = base;
            scratch += "-" + std::to_string(attempt);
            if (fs::create_directory(scratch)) break;
            scratch.clear();
        }
        require(!scratch.empty(), "could not create filesystem fixture");
        root = scratch / "root";
        outside = scratch / "outside";
        require(fs::create_directory(root) && fs::create_directory(outside), "fixture setup failed");
        require(keel_osfs_init(&os, path_utf8(root).c_str()) == KEEL_IO_OK, "OsFs init failed");
    }

    ~FsFixture() {
        keel_osfs_destroy(&os);
        fs::remove_all(scratch);
    }
};

keel_io_err_t atomic_write(keel_fs_t fs, std::string_view path, std::string_view payload) {
    return fs.write_atomic(fs.ctx, fs.read_only, path_view(path),
                           reinterpret_cast<const uint8_t*>(payload.data()), payload.size());
}

std::string bounded_read(keel_fs_t fs, std::string_view path) {
    std::array<uint8_t, 128> buffer{};
    size_t n = 0;
    require(fs.read_bounded(fs.ctx, path_view(path), buffer.data(), buffer.size(), &n) == KEEL_IO_OK,
            "bounded VFS read failed");
    return {reinterpret_cast<const char*>(buffer.data()), n};
}

void test_linear_io_native() {
    FsFixture fixture;
    auto path = fixture.root / "linear-io.bin";
#if defined(_WIN32)
    auto file = CreateFileW(path.c_str(), GENERIC_READ | GENERIC_WRITE,
                            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
                            CREATE_NEW, FILE_FLAG_OVERLAPPED, nullptr);
    require(file != INVALID_HANDLE_VALUE, "create overlapped file");
    auto fd = reinterpret_cast<intptr_t>(file);
    SYSTEM_INFO info{};
    GetSystemInfo(&info);
    auto page_size = static_cast<size_t>(info.dwPageSize);
#else
    auto fd = open(path.c_str(), O_CREAT | O_EXCL | O_RDWR | O_CLOEXEC, 0600);
    require(fd >= 0, "create positional I/O file");
    auto page_size = static_cast<size_t>(sysconf(_SC_PAGESIZE));
#endif
#if defined(__linux__)
    const char* uring_env = std::getenv("KEEL_IO_URING");
    const bool was_set = uring_env != nullptr;
    const std::string previous = was_set ? uring_env : "";
    require(unsetenv("KEEL_IO_URING") == 0, "clear io_uring option");
    auto* default_loop = keel_io_loop_create();
    require(default_loop && keel_io_loop_backend(default_loop) == KEEL_IO_BACKEND_EPOLL,
            "use epoll by default for positional file I/O");
    keel_io_loop_destroy(default_loop);
    require(setenv("KEEL_IO_URING", "1", 1) == 0, "request io_uring");
#endif
    auto* loop = keel_io_loop_create();
#if defined(__linux__)
    require((was_set ? setenv("KEEL_IO_URING", previous.c_str(), 1) : unsetenv("KEEL_IO_URING")) == 0,
            "restore io_uring option");
#endif
    require(loop, "create native linear I/O loop");
#if defined(_WIN32)
    require(keel_io_loop_backend(loop) == KEEL_IO_BACKEND_IOCP, "use IOCP for overlapped file");
#elif defined(__linux__)
    require(keel_io_loop_backend(loop) == KEEL_IO_BACKEND_IO_URING ||
            keel_io_loop_backend(loop) == KEEL_IO_BACKEND_EPOLL, "select io_uring or epoll fallback");
#else
    require(keel_io_loop_backend(loop) == KEEL_IO_BACKEND_KQUEUE, "use kqueue for positional file I/O");
#endif

    auto* buf = keel_iobuf_alloc(reactor_payload.size());
    auto* data = keel_iobuf_data(buf);
    require(data && reinterpret_cast<uintptr_t>(data) % page_size == 0, "allocate page-aligned DMA buffer");
    auto* identity = buf;
    std::memcpy(data, reactor_payload.data(), reactor_payload.size());

    auto narrow = keel_cap_push_attenuated({KEEL_CAP_FS_READ});
    require(!keel_io_submit_write(loop, fd, &buf, 4) && buf == identity,
            "denied I/O leaves the buffer with its owner");
    keel_cap_pop(narrow);
#if defined(_WIN32)
    auto read_only = CreateFileW(path.c_str(), GENERIC_READ,
                                 FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
                                 OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    require(read_only != INVALID_HANDLE_VALUE, "open read-only file for authority test");
    require(!keel_io_submit_write(loop, reinterpret_cast<intptr_t>(read_only), &buf, 4) && buf == identity,
            "reopen for IOCP preserves the supplied handle's data access");
    CloseHandle(read_only);
#endif
    auto* write = keel_io_submit_write(loop, fd, &buf, 4);
    require(write && !buf && keel_iobuf_state(identity) == KEEL_IOBUF_IN_FLIGHT_KERNEL &&
            !keel_iobuf_data(identity) && !keel_iobuf_free(identity), "submission consumes exclusive buffer ownership");
    keel_io_result_t result{};
    require(keel_io_await_inflight(write, &result, &buf) == KEEL_IO_OK && result.error == KEEL_IO_OK &&
            result.transferred == reactor_payload.size() && buf == identity, "await returns buffer after original write CQE");
    require(keel_iobuf_state(buf) == KEEL_IOBUF_OWNED_USER, "completed write returns user ownership");
    std::memset(keel_iobuf_data(buf), 0, keel_iobuf_size(buf));

    auto* read = keel_io_submit_read(loop, fd, &buf, 4);
    require(read && !buf && keel_io_await_inflight(read, &result, &buf) == KEEL_IO_OK &&
            result.error == KEEL_IO_OK && result.transferred == reactor_payload.size() && buf == identity &&
            std::memcmp(keel_iobuf_data(buf), reactor_payload.data(), result.transferred) == 0,
            "read completion returns bytes from the requested offset");

    read = keel_io_submit_read(loop, fd, &buf, 1024);
    require(read && keel_io_await_inflight(read, &result, &buf) == KEEL_IO_OK &&
            result.error == KEEL_IO_EOF && !result.transferred && buf == identity,
            "EOF completion also returns its buffer");
    read = keel_io_submit_read(loop, fd, &buf, 4);
    require(read && !buf, "submit read before releasing caller descriptor");
#if defined(_WIN32)
    CloseHandle(file);
#else
    close(fd);
#endif
    keel_io_cancel_inflight(read);
    require(keel_io_loop_destroy(loop) && !keel_iobuf_live_count(), "native shutdown drains canceled file I/O");
}

void test_linear_io_simulated() {
    auto* loop = keel_io_loop_create_simulated();
    require(loop, "create simulated completion loop");
    auto* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    require(arena, "create arena for invalid buffer submission");
    auto ref = keel_chunk_mgr_alloc(arena, 64);
    require(ref.ptr, "allocate island pointer");
    auto* forged = static_cast<keel_iobuf_t*>(ref.ptr);
    require(!keel_io_submit_read(loop, -1, &forged, 0) && forged == ref.ptr && !keel_iobuf_free(forged),
            "reject an island pointer without consuming it as IoBuf");
    keel_chunk_mgr_dispose(arena);

    auto* buf = keel_iobuf_alloc(64);
    auto* observed = buf;
    auto* bytes = static_cast<uint8_t*>(keel_iobuf_data(buf));
    require(bytes, "allocate delayed completion buffer");
    bytes[0] = 42;
    auto* read = keel_io_submit_read(loop, -1, &buf, 0);
    auto id = keel_io_inflight_id(read);
    require(read && !buf && !keel_io_loop_destroy(loop), "loop refuses shutdown while user owns an operation");
    keel_io_cancel_inflight(read);
    require(keel_iobuf_state(observed) == KEEL_IOBUF_ORPHANED_AWAITING_CQE &&
            keel_io_orphan_count(loop) == 1 && keel_iobuf_live_count() == 1 &&
            bytes[0] == 42 && !keel_iobuf_data(observed) && !keel_iobuf_free(observed),
            "orphan retains its buffer with no user access until original CQE");
    require(!keel_io_sim_post_cqe(loop, 0, {0, KEEL_IO_OK}) && !keel_io_reap_orphans(loop) &&
            !keel_io_loop_destroy(loop), "cancel acknowledgment cannot retire the original operation");

    struct TrapIo {
        keel_io_loop_t* loop;
        uint64_t id;
    } trap_io{loop, 0};
    keel_trap_info_t trap{};
    auto* mark = keel_cleanup_top();
    require(!keel_rt_isolate_call(+[](void* arg) -> int64_t {
        auto& s = *static_cast<TrapIo*>(arg);
        auto* buf = keel_iobuf_alloc(64);
        auto* io = keel_io_submit_write(s.loop, -1, &buf, 0);
        require(io && !buf && keel_cleanup_top()->kind == KEEL_CLEANUP_KIND_USING, "arm I/O using cleanup");
        s.id = keel_io_inflight_id(io);
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap while I/O is pending");
        return 0;
    }, &trap_io, nullptr, nullptr, nullptr, &trap) && trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC &&
            keel_cleanup_top() == mark && keel_io_orphan_count(loop) == 2 && keel_iobuf_live_count() == 2,
            "trap moves the operation to the orphan table and restores cleanup_top");
    require(keel_io_sim_post_cqe(loop, trap_io.id, {0, KEEL_IO_CANCELED}) &&
            !keel_io_sim_post_cqe(loop, trap_io.id, {0, KEEL_IO_CANCELED}) && keel_io_reap_orphans(loop) == 1 &&
            keel_io_orphan_count(loop) == 1 && keel_iobuf_live_count() == 1 && bytes[0] == 42,
            "an out-of-order CQE only retires its matching orphan");
    require(keel_io_sim_post_cqe(loop, id, {1, KEEL_IO_OK}) && keel_iobuf_live_count() == 1 &&
            keel_io_reap_orphans(loop) == 1 && !keel_iobuf_live_count(),
            "a successful original completion also retires a canceled operation");

    buf = keel_iobuf_alloc(64);
    read = keel_io_submit_read(loop, -1, &buf, 0);
    auto later = keel_io_inflight_id(read);
    require(read && !keel_io_sim_post_cqe(loop, id, {0, KEEL_IO_CANCELED}) &&
            keel_io_sim_post_cqe(loop, later, {1, KEEL_IO_OK}) && !keel_io_reap_orphans(loop),
            "a recycled table slot ignores the former operation's CQE");
    keel_io_cancel_inflight(read);
    require(keel_io_reap_orphans(loop) == 1 && !keel_iobuf_live_count() && keel_io_loop_destroy(loop),
            "cancel after the original CQE retires immediately");
}

void test_linear_io_await_cancellation() {
    struct AwaitIo {
        keel_io_loop_t* loop;
        keel_exec_rec_t* exec = nullptr;
        uint64_t id = 0;
        std::binary_semaphore parking{0};
    } state{keel_io_loop_create_simulated()};
    auto* scheduler = keel_ws_sched_create(1, 4);
    require(state.loop && scheduler, "create canceled await test domain");
    require(keel_ws_sched_spawn(scheduler, +[](void* arg) {
        auto& state = *static_cast<AwaitIo*>(arg);
        state.exec = keel_task_current_exec();
        auto* buf = keel_iobuf_alloc(64);
        auto* read = keel_io_submit_read(state.loop, -1, &buf, 0);
        require(read && !buf, "submit delayed read");
        state.id = keel_io_inflight_id(read);
        keel_carrier_set_switch_observer(before_park, &state.parking);
        keel_io_result_t result{};
        require(keel_io_await_inflight(read, &result, &buf) == KEEL_IO_CANCELED && !buf,
                "sticky task cancellation interrupts await without returning the buffer");
        keel_carrier_set_switch_observer(nullptr, nullptr);
        buf = keel_iobuf_alloc(64);
        require(buf && !keel_io_submit_read(state.loop, -1, &buf, 0) && keel_iobuf_free(buf),
                "canceled task cannot submit another operation");
    }, &state) == KEEL_SPAWN_OK, "spawn awaiter");
    require(state.parking.try_acquire_for(4s), "await parks the carrier");
    keel_task_cancel_exec(state.exec);
    require(keel_ws_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 4 * second_ns) &&
            keel_io_orphan_count(state.loop) == 1 && keel_iobuf_live_count() == 1,
            "canceled await leaves the original operation in the orphan table");
    require(keel_io_sim_post_cqe(state.loop, state.id, {0, KEEL_IO_CANCELED}) &&
            keel_io_reap_orphans(state.loop) == 1 && !keel_iobuf_live_count() && keel_io_loop_destroy(state.loop),
            "canceled await reaps the buffer on the original CQE");
    keel_ws_sched_destroy(scheduler);
}

void test_linear_io_backpressure() {
    auto* loop = keel_io_loop_create_simulated();
    require(loop, "create completion loop for admission test");
    std::array<uint64_t, 128> orphans{};
    size_t admitted = 0;
    for (; admitted < orphans.size(); ++admitted) {
        auto* buf = keel_iobuf_alloc(64);
        require(buf, "allocate buffer for admission test");
        auto* read = keel_io_submit_read(loop, -1, &buf, 0);
        if (!read) {
            require(buf && keel_iobuf_free(buf), "backpressure leaves rejected buffer with caller");
            break;
        }
        require(!buf, "successful admission consumes buffer");
        orphans[admitted] = keel_io_inflight_id(read);
        keel_io_cancel_inflight(read);
    }
    require(admitted && admitted < orphans.size() && keel_io_orphan_count(loop) == admitted &&
            keel_iobuf_live_count() == admitted, "orphans retain their admission credits until original CQEs");
    for (size_t i = 0; i < admitted; ++i) {
        require(keel_io_sim_post_cqe(loop, orphans[i], {0, KEEL_IO_CANCELED}), "post matching completion at capacity");
    }
    require(keel_io_reap_orphans(loop) == admitted && !keel_iobuf_live_count(), "reap every slot at capacity");
    auto* buf = keel_iobuf_alloc(64);
    auto* read = keel_io_submit_read(loop, -1, &buf, 0);
    require(read && keel_io_sim_post_cqe(loop, keel_io_inflight_id(read), {0, KEEL_IO_OTHER}) &&
            keel_io_reap_orphans(loop) == 0, "reclaimed slots can admit a new request");
    keel_io_result_t result{};
    require(keel_io_await_inflight(read, &result, &buf) == KEEL_IO_OK && result.error == KEEL_IO_OTHER &&
            buf && keel_iobuf_free(buf) && !keel_iobuf_live_count() && keel_io_loop_destroy(loop),
            "an I/O error completion returns buffer ownership");
}

void test_fs_attenuation() {
    FsFixture fixture;
    const auto path = path_view("file");
    const uint8_t value = 42;
    uint8_t output = 0;
    size_t count = 0;
    auto disk = keel_osfs_as_fs(&fixture.os);
    require(disk.write_atomic(disk.ctx, false, path, &value, 1) == KEEL_IO_OK, "seed file");
    auto read_only = keel_cap_push_attenuated({KEEL_CAP_FS_READ});
    require(disk.read_bounded(disk.ctx, path, &output, 1, &count) == KEEL_IO_OK && output == value,
            "read authority permits bounded reads");
    require(disk.write_atomic(disk.ctx, false, path, &value, 1) == KEEL_IO_PERMISSION_DENIED &&
            keel_osfs_write_at(&fixture.os, path, 0, &value, 1, &count) == KEEL_IO_PERMISSION_DENIED &&
            keel_osfs_remove(&fixture.os, path) == KEEL_IO_PERMISSION_DENIED &&
            keel_osfs_mkdir_all(&fixture.os, path_view("dir")) == KEEL_IO_PERMISSION_DENIED,
            "write authority is checked through all OsFs mutation paths");
    auto denied = keel_cap_push_attenuated({KEEL_CAP_FS_WRITE});
    require(keel_osfs_read_at(&fixture.os, path, 0, &output, 1, &count) == KEEL_IO_PERMISSION_DENIED,
            "disjoint nested scope denies reads");
    keel_cap_pop(denied);
    keel_cap_pop(read_only);

    keel_memfs_t mem{};
    auto mem_view = keel_memfs_as_fs(&mem);
    auto write_only = keel_cap_push_attenuated({KEEL_CAP_FS_WRITE});
    require(mem_view.write_atomic(mem_view.ctx, false, path, &value, 1) == KEEL_IO_OK &&
            mem_view.read_bounded(mem_view.ctx, path, &output, 1, &count) == KEEL_IO_PERMISSION_DENIED,
            "MemFs enforces write-only scope");
    keel_cap_pop(write_only);
    keel_memfs_destroy(&mem);
}

void test_fs_os_scalars_and_scoped_strings() {
    FsFixture fixture;
    int64_t fs = keel_fs_os_open(path_utf8(fixture.root).c_str());
    require(fs != 0, "open scalar filesystem capability");
    require(keel_fs_os_exists(fs, "missing") == 0 && keel_fs_os_is_file(fs, "missing") == 0,
            "missing entries are absent");
    require(keel_fs_os_mkdir_all(fs, "nested") == KEEL_IO_OK &&
                keel_fs_os_write_atomic(fs, "a.txt", "hello") == KEEL_IO_OK &&
                keel_fs_os_write_atomic(fs, "nested/b.txt", "old") == KEEL_IO_OK,
            "create scalar filesystem entries");
    require(keel_fs_os_exists(fs, "nested") == 1 && keel_fs_os_is_dir(fs, "nested") == 1 &&
                keel_fs_os_exists(fs, "a.txt") == 1 && keel_fs_os_is_file(fs, "a.txt") == 1 &&
                keel_fs_os_is_dir(fs, "a.txt") == 0,
            "scalar existence and type probes agree");
    require(keel_fs_os_rename(fs, "a.txt", "nested/b.txt") == KEEL_IO_OK &&
                !keel_fs_os_exists(fs, "a.txt") && keel_fs_os_is_file(fs, "nested/b.txt"),
            "scalar rename replaces the named destination in another directory");

    auto* arena = static_cast<keel_chunk_mgr_t*>(keel_arena_create(KEEL_CHUNK_SIZE));
    keel_mem_push(arena);
    const char* text = keel_fs_os_read_string(fs, "nested/b.txt", 64);
    require(std::strcmp(text, "hello") == 0 &&
                keel_chunk_validate({const_cast<char*>(text), arena->generation}),
            "scoped read_string uses the active arena");
    const char* entries = keel_fs_os_read_dir(fs, "nested");
    require(std::strcmp(entries, "b.txt\n") == 0 &&
                keel_chunk_validate({const_cast<char*>(entries), arena->generation}),
            "scoped read_dir is sorted and arena-allocated");
    keel_mem_pop();
    keel_arena_destroy(arena);
    require(!keel_chunk_validate({const_cast<char*>(entries), arena->generation}),
            "scoped fs strings retire with the arena");

    const char* cwd = keel_os_cwd();
    require(cwd && *cwd && std::strlen(cwd) > 1, "report the current working directory");
    std::free(const_cast<char*>(cwd));
    require(keel_os_pid() > 0 && keel_wall_now_ns() > 1'700'000'000'000'000'000LL,
            "report pid and wall-clock nanoseconds");
    require(keel_os_args_count() >= 0, "argument count is always available");
    keel_fs_os_destroy(fs);
}

void test_osfs_and_mounts() {
    FsFixture fixture;
    auto* os = &fixture.os;
    auto disk = keel_osfs_as_fs(os);
    const auto file = path_view("nested/child/state");
    require(keel_osfs_mkdir_all(os, path_view("nested/./child//")) == KEEL_IO_OK &&
                keel_osfs_mkdir_all(os, path_view("nested/child")) == KEEL_IO_OK,
            "recursive mkdir failed");
    require(atomic_write(disk, "nested/child/state", "abcdef") == KEEL_IO_OK,
            "initial atomic write failed");
    size_t n;
    uint8_t buf[8]{};
    require(keel_osfs_read_at(os, file, 3, buf, sizeof(buf), &n) == KEEL_IO_OK &&
                n == 3 && std::memcmp(buf, "def", n) == 0,
            "positional read/EOF failed");
    const uint8_t patch[] = {'X', 'Y'};
    require(keel_osfs_write_at(os, file, 2, patch, sizeof(patch), &n) == KEEL_IO_OK && n == 2,
            "positional write failed");
    require(bounded_read(disk, "nested/child/state") == "abXYef", "positional write corrupted data");
    require(keel_osfs_write_at(os, file, UINT64_MAX, patch, sizeof(patch), &n) ==
                KEEL_IO_LIMIT_EXCEEDED && n == 0,
            "positional write allowed an overflowing offset");
    require(disk.read_bounded(disk.ctx, file, buf, 1, &n) == KEEL_IO_LIMIT_EXCEEDED && n == 0,
            "read_bounded exceeded its limit");
    require(atomic_write(disk, "nested/child/state", "new") == KEEL_IO_OK &&
                bounded_read(disk, "nested/child/state") == "new",
            "atomic replace retained old bytes");

    auto readonly_disk = keel_fs_read_only(keel_fs_read_only(disk));
    require(atomic_write(readonly_disk, "nested/child/state", "unexpected") == KEEL_IO_READ_ONLY &&
                readonly_disk.write_atomic(readonly_disk.ctx, false, file, patch, sizeof(patch)) ==
                    KEEL_IO_READ_ONLY &&
                readonly_disk.remove_file(readonly_disk.ctx, false, file) == KEEL_IO_READ_ONLY &&
                bounded_read(readonly_disk, "nested/child/state") == "new",
            "read-only narrowing failed");

    keel_memfs_t memory;
    keel_memfs_init(&memory);
    const uint8_t asset_data[] = {'o', 'k'};
    const keel_embed_entry_t asset{"logo", asset_data, sizeof(asset_data)};
    const keel_embedfs_t assets{&asset, 1};
    keel_mountfs_t router;
    keel_mountfs_init(&router);
    require(keel_mountfs_mount(&router, "disk", disk) &&
                keel_mountfs_mount(&router, "locked", readonly_disk) &&
                keel_mountfs_mount(&router, "assets", keel_embedfs_as_fs(&assets)) &&
                keel_mountfs_mount(&router, "memory", keel_memfs_as_fs(&memory)),
            "could not mount backends");
    auto vfs = keel_mountfs_as_fs(&router);
    require(atomic_write(vfs, "disk/nested/child/state", "mounted") == KEEL_IO_OK &&
                atomic_write(vfs, "memory/state", "volatile") == KEEL_IO_OK &&
                bounded_read(vfs, "disk/nested/child/state") == "mounted" &&
                bounded_read(vfs, "locked/nested/child/state") == "mounted" &&
                bounded_read(vfs, "assets/logo") == "ok" &&
                bounded_read(vfs, "memory/state") == "volatile",
            "mount composition failed");
    require(atomic_write(vfs, "locked/nested/child/state", "bad") == KEEL_IO_READ_ONLY &&
                atomic_write(vfs, "assets/logo", "bad") == KEEL_IO_READ_ONLY &&
                atomic_write(keel_fs_read_only(vfs), "memory/state", "bad") == KEEL_IO_READ_ONLY,
            "mount did not preserve read-only capabilities");
    keel_memfs_destroy(&memory);

    char first[64], second[64];
    require(keel_osfs_temp_dir(os, first, 1) == KEEL_IO_LIMIT_EXCEEDED &&
                keel_osfs_temp_dir(os, first, sizeof(first)) == KEEL_IO_OK &&
                keel_osfs_temp_dir(os, second, sizeof(second)) == KEEL_IO_OK &&
                std::strcmp(first, second) != 0 && fs::is_directory(fixture.root / first) &&
                fs::is_directory(fixture.root / second),
            "temp directory creation or uniqueness failed");
    require(keel_osfs_remove(os, path_view(first)) == KEEL_IO_OK &&
                keel_osfs_remove(os, path_view(second)) == KEEL_IO_OK &&
                vfs.remove_file(vfs.ctx, vfs.read_only, path_view("disk/nested/child/state")) ==
                    KEEL_IO_OK &&
                keel_osfs_remove(os, path_view("nested/child")) == KEEL_IO_OK,
            "confined removal failed");
}

#if defined(_WIN32)
void make_directory_link(const fs::path& link, const fs::path& target) {
    require(fs::create_directory(link), "junction directory setup failed");
    std::wstring nt = L"\\??\\" + target.native();
    struct MountPoint {
        DWORD tag;
        WORD length, reserved;
        WORD substitute_offset, substitute_length, print_offset, print_length;
        wchar_t names[2048];
    } point{};
    require(nt.size() + target.native().size() + 2 < std::size(point.names),
            "junction name too long");
    point.tag = IO_REPARSE_TAG_MOUNT_POINT;
    point.substitute_length = static_cast<WORD>(nt.size() * sizeof(wchar_t));
    point.print_offset = static_cast<WORD>(point.substitute_length + sizeof(wchar_t));
    point.print_length = static_cast<WORD>(target.native().size() * sizeof(wchar_t));
    point.length = static_cast<WORD>(8 + point.print_offset + point.print_length + sizeof(wchar_t));
    std::memcpy(point.names, nt.c_str(), point.print_offset);
    std::memcpy(reinterpret_cast<char*>(point.names) + point.print_offset, target.c_str(),
                point.print_length + sizeof(wchar_t));
    HANDLE handle = CreateFileW(link.c_str(), GENERIC_WRITE, 0, nullptr, OPEN_EXISTING,
                                FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, nullptr);
    require(handle != INVALID_HANDLE_VALUE, "could not open junction");
    DWORD bytes;
    BOOL created = DeviceIoControl(handle, FSCTL_SET_REPARSE_POINT, &point, 8 + point.length,
                                   nullptr, 0, &bytes, nullptr);
    CloseHandle(handle);
    require(created, "could not create NTFS junction");
}

bool make_file_link(const fs::path& link, const fs::path& target) {
    constexpr DWORD allow_unprivileged = 0x2;
    if (CreateSymbolicLinkW(link.c_str(), target.c_str(), allow_unprivileged)) return true;
    if (GetLastError() == ERROR_INVALID_PARAMETER &&
        CreateSymbolicLinkW(link.c_str(), target.c_str(), 0)) return true;
    require(GetLastError() == ERROR_PRIVILEGE_NOT_HELD, "file symlink creation failed");
    std::fputs("file symlink case skipped on Windows without symlink privilege\n", stderr);
    return false;
}
#else
void make_directory_link(const fs::path& link, const fs::path& target) {
    fs::create_directory_symlink(target, link);
}

bool make_file_link(const fs::path& link, const fs::path& target) {
    fs::create_symlink(target, link);
    return true;
}
#endif

void assert_blocked(keel_osfs_t* os, std::string_view path) {
    auto disk = keel_osfs_as_fs(os);
    auto denied = [](keel_io_err_t status) {
        return status == KEEL_IO_PERMISSION_DENIED || status == KEEL_IO_INVALID_PATH;
    };
    uint8_t buffer[32];
    uint8_t byte = 'X';
    size_t n;
    require(denied(disk.read_bounded(disk.ctx, path_view(path), buffer, sizeof(buffer), &n)) &&
                denied(atomic_write(disk, path, "changed")) &&
                denied(keel_osfs_write_at(os, path_view(path), 0, &byte, 1, &n)) &&
                denied(keel_osfs_remove(os, path_view(path))),
            "OsFs accepted an escaping path");
}

void test_osfs_confinement() {
    FsFixture fixture;
    const fs::path sentinel = fixture.outside / "sentinel";
    std::ofstream(sentinel, std::ios::binary) << "outside";
    make_directory_link(fixture.root / "hop", fixture.outside);
    bool file_link = make_file_link(fixture.root / "escape", sentinel);
    auto* os = &fixture.os;
    assert_blocked(os, "../outside/sentinel");
    assert_blocked(os, path_utf8(sentinel));
    assert_blocked(os, "hop/sentinel");
    const char embedded_nul[] = "sentinel\0/hidden";
    assert_blocked(os, std::string_view(embedded_nul, sizeof(embedded_nul) - 1));
    assert_blocked(os, "C:\\outside\\sentinel");
    if (file_link) {
        assert_blocked(os, "escape");
        require(fs::is_symlink(fixture.root / "escape"), "final symlink was removed or replaced");
    }
    require(keel_osfs_mkdir_all(os, path_view("hop/created")) != KEEL_IO_OK &&
                !fs::exists(fixture.outside / "created"),
            "mkdir crossed a directory link");

#if !defined(_WIN32)
    const auto stable = fixture.root / "stable";
    const auto staged = fixture.root / "staged";
    const auto link = fixture.root / "alternate";
    require(fs::create_directory(stable), "substitution fixture setup failed");
    make_directory_link(link, fixture.outside);
    std::binary_semaphore started{0};
    std::thread attacker([&] {
        fs::rename(stable, staged);
        fs::rename(link, stable);
        started.release();
        for (int i = 0; i < 200; ++i) {
            fs::rename(stable, link);
            fs::rename(staged, stable);
            fs::rename(stable, staged);
            fs::rename(link, stable);
        }
    });
    require(started.try_acquire_for(2s), "substitution thread did not start");
    for (int i = 0; i < 200; ++i) {
        uint8_t payload = 'X';
        size_t n;
        keel_osfs_write_at(os, path_view("stable/sentinel"), 0, &payload, 1, &n);
    }
    attacker.join();
#endif

    std::ifstream check(sentinel, std::ios::binary);
    const std::string actual{std::istreambuf_iterator<char>(check), {}};
    require(actual == "outside", "outside sentinel was modified");
}

#if defined(__APPLE__) || defined(__linux__)
void test_osfs_root_path_identity() {
    FsFixture fixture;
    auto disk = keel_osfs_as_fs(&fixture.os);
    require(fs::create_directory(fixture.root / "directory"), "create a nested directory");
    require(atomic_write(disk, "directory/record", "original") == KEEL_IO_OK &&
                bounded_read(disk, "directory//./record") == "original",
            "open a normalized nested path from the root");

    const auto moved = fixture.scratch / "root-neighbor";
    fs::rename(fixture.root, moved);
    require(fs::create_directory(fixture.root), "recreate the original root pathname");
    std::ofstream(fixture.root / "record") << "different directory";
#if defined(__APPLE__)
    // The sibling shares the original path prefix but is outside its boundary.
    assert_blocked(&fixture.os, "directory/record");
    require(keel_osfs_mkdir_all(&fixture.os, path_view("directory/new")) == KEEL_IO_PERMISSION_DENIED &&
                !fs::exists(moved / "directory" / "new"), "Darwin rejects the moved parent");
    require(fs::exists(moved / "directory" / "record"), "Darwin preserves the moved directory entry");
#else
    require(bounded_read(disk, "directory/record") == "original",
            "Linux resolves the full path relative to the original root descriptor");
    uint8_t byte;
    size_t count;
    require(keel_osfs_read_at(&fixture.os, path_view("record"), 0, &byte, 1, &count) ==
                KEEL_IO_NOT_FOUND, "Linux never reopens the old root pathname");
#endif
}
#endif

void test_osfs_atomic_visibility() {
    FsFixture fixture;
    auto disk = keel_osfs_as_fs(&fixture.os);
    const std::string old(8192, 'a');
    const std::string fresh(16384, 'b');
    require(atomic_write(disk, "record", old) == KEEL_IO_OK, "visibility setup failed");
#if defined(_WIN32)
    constexpr size_t reader_count = 4;
    constexpr int replacements = 128;
#else
    constexpr size_t reader_count = 1;
    constexpr int replacements = 24;
#endif
    std::counting_semaphore<reader_count> started{0};
    std::atomic<bool> done{false};
    auto read_while_replacing = [&] {
        std::array<uint8_t, 16384> bytes{};
        bool first_read = true;
        do {
            size_t n;
            require(disk.read_bounded(disk.ctx, path_view("record"), bytes.data(), bytes.size(), &n) ==
                        KEEL_IO_OK, "concurrent atomic reader failed");
            std::string_view observed(reinterpret_cast<const char*>(bytes.data()), n);
            require(observed == old || observed == fresh, "reader saw a partial replacement");
            if (first_read) {
                started.release();
                first_read = false;
            }
        } while (!done.load(std::memory_order_acquire));
    };
    std::array<std::thread, reader_count> readers;
    for (auto& reader : readers) reader = std::thread(read_while_replacing);
    for (size_t i = 0; i < reader_count; ++i)
        require(started.try_acquire_for(2s), "atomic reader did not start");
    for (int i = 0; i < replacements; ++i)
        require(atomic_write(disk, "record", i % 2 ? old : fresh) == KEEL_IO_OK,
                "concurrent atomic replacement failed");
    done.store(true, std::memory_order_release);
    for (auto& reader : readers) reader.join();
}

#if !defined(_WIN32)
void test_osfs_temp_entry_identity() {
    FsFixture fixture;
    std::ofstream(fixture.root / "owned") << "open file";
    std::ofstream(fixture.root / "other") << "different file";
    fs::create_symlink("owned", fixture.root / "link");
    int parent = open(fixture.root.c_str(), O_RDONLY | O_DIRECTORY);
    require(parent >= 0, "open identity fixture directory");
    int file = openat(parent, "owned", O_RDONLY);
    require(file >= 0, "open owned fixture file");
    require(keel_osfs_same_file_entry(file, parent, "owned") &&
                !keel_osfs_same_file_entry(file, parent, "other") &&
                !keel_osfs_same_file_entry(file, parent, "link") &&
                !keel_osfs_same_file_entry(file, parent, "missing"),
            "publish and discard guard requires the open inode and never follows links");
    require(close(file) == 0 && close(parent) == 0, "close identity fixture");
}

void test_osfs_failed_write_cleans_up() {
    FsFixture fixture;
    auto disk = keel_osfs_as_fs(&fixture.os);
    require(atomic_write(disk, "record", "stable") == KEEL_IO_OK, "failed-write setup failed");
    struct rlimit initial{};
    require(getrlimit(RLIMIT_FSIZE, &initial) == 0, "could not read file size limit");
    auto previous = std::signal(SIGXFSZ, SIG_IGN);
    require(previous != SIG_ERR, "could not ignore file size signal");
    auto limit = initial;
    limit.rlim_cur = 1;
    require(setrlimit(RLIMIT_FSIZE, &limit) == 0, "could not inject partial write");
    auto failure = atomic_write(disk, "record", "replacement");
    require(setrlimit(RLIMIT_FSIZE, &initial) == 0 && std::signal(SIGXFSZ, previous) != SIG_ERR,
            "could not restore file size limit");
    require(failure != KEEL_IO_OK && bounded_read(disk, "record") == "stable",
            "failed write changed the visible file");
    size_t entries = 0;
    for (const auto& entry : fs::directory_iterator(fixture.root)) {
        require(entry.path().filename() == "record", "failed write leaked a temp file");
        ++entries;
    }
    require(entries == 1, "old file disappeared after failed write");
}
#endif

}  // namespace

int main() {
    test_attenuation_cap();
    test_hierarchical_budget();
    test_linear_io_native();
    test_linear_io_simulated();
    test_linear_io_await_cancellation();
    test_linear_io_backpressure();
#if !defined(_WIN32)
    test_osfs_temp_entry_identity();
    test_osfs_failed_write_cleans_up();
#endif
    test_read_interleaving(false);
    test_read_interleaving(true);
    test_socket_reactor(1);
    test_socket_reactor(4);
    test_udp_reactor();
    test_http_keep_alive();
    test_http_incomplete_message();
    test_http_header_syntax();
    test_buffered_http_requests();
    test_buffered_http_rejections();
    test_buffered_http_responses();
    test_sharded_http_keep_alive();
    test_reactor_deadlines_and_cancel();
    test_reactor_watch_rehash_stress();
    test_reactor_async_watch();
    test_reactor_close_wake_order();
    auto* standalone = keel_reactor_create();
    for (auto* reactor : {standalone, keel_default_reactor()}) {
#if defined(_WIN32)
        test_reactor_socket_close_during_poll(reactor);
#else
        test_reactor_descriptor_reuse(reactor);
#endif
    }
    keel_reactor_destroy(standalone);
    test_offload_saturation();
    test_offload_shutdown();
    test_offload_deadlines();
    test_single_carrier_destroy();
    test_legacy_offload();
    test_fs_os_scalars_and_scoped_strings();
    test_fs_attenuation();
    test_osfs_and_mounts();
    test_osfs_confinement();
#if defined(__APPLE__) || defined(__linux__)
    test_osfs_root_path_identity();
#endif
    test_osfs_atomic_visibility();
    return 0;
}
