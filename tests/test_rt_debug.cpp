#include "keel/runtime/rt_debug.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_stackless.h"

#include <array>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <thread>

#if !defined(_WIN32)
#include <signal.h>
#include <sys/resource.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#endif

#if !defined(_WIN32)
static_assert(std::atomic<unsigned>::is_always_lock_free);
static std::atomic<unsigned> split_crash_write{};

// Force the runtime's packet write to make partial progress while a second
// thread enters a crash path. writev and nanosleep are signal-safe.
extern "C" ssize_t write(int fd, const void* bytes, size_t size) {
    const bool packet = size == KEEL_CRASH_PACKET_V2_WIRE_SIZE ||
                        size == KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE;
    if (packet && split_crash_write.load(std::memory_order_acquire) == 1) {
        iovec first{const_cast<void*>(bytes), size / 2};
        const ssize_t written = writev(fd, &first, 1);
        split_crash_write.store(2, std::memory_order_release);
        const timespec pause{0, 1000000};
        while (split_crash_write.load(std::memory_order_acquire) != 3)
            nanosleep(&pause, nullptr);
        const timespec deadline{0, 100000000};
        nanosleep(&deadline, nullptr);
        return written;
    }
    iovec whole{const_cast<void*>(bytes), size};
    return writev(fd, &whole, 1);
}
#endif

#if defined(__APPLE__) || defined(__GLIBC__)
static std::atomic<keel_os_thread_id_t> allocation_watch{};
static std::atomic<unsigned> allocations{};

static void note_allocation() {
    const auto watched = allocation_watch.load(std::memory_order_relaxed);
    if (watched && keel_os_thread_is_current(watched)) {
        allocations.fetch_add(1, std::memory_order_relaxed);
    }
}
#endif

#if defined(__APPLE__)
using MallocLogger = void (*)(uint32_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uint32_t);
extern "C" MallocLogger malloc_logger;

static void log_allocation(uint32_t type, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uint32_t) {
    if (type & 2u) note_allocation(); // libmalloc's allocation event bit
}
#elif defined(__GLIBC__)
extern "C" void* __libc_malloc(size_t);
extern "C" void* __libc_calloc(size_t, size_t);
extern "C" void* __libc_realloc(void*, size_t);

extern "C" void* malloc(size_t size) noexcept {
    note_allocation();
    return __libc_malloc(size);
}

extern "C" void* calloc(size_t count, size_t size) noexcept {
    note_allocation();
    return __libc_calloc(count, size);
}

extern "C" void* realloc(void* ptr, size_t size) noexcept {
    note_allocation();
    return __libc_realloc(ptr, size);
}
#endif

namespace {
void require(bool condition, const char* message) {
    if (condition) return;
    std::fprintf(stderr, "rt_debug: %s\n", message);
    std::abort();
}

#if defined(__APPLE__) || defined(__GLIBC__)
struct AllocationWatch {
    AllocationWatch() {
#if defined(__APPLE__)
        previous = malloc_logger;
        malloc_logger = log_allocation;
#endif
        allocations.store(0, std::memory_order_relaxed);
        allocation_watch.store(keel_os_thread_id(), std::memory_order_relaxed);
    }

    ~AllocationWatch() {
        allocation_watch.store({}, std::memory_order_relaxed);
#if defined(__APPLE__)
        malloc_logger = previous;
#endif
    }

#if defined(__APPLE__)
    MallocLogger previous;
#endif
};

void verify_allocation_watch() {
    AllocationWatch watch;
    void* (*volatile allocate)(size_t) = std::malloc;
    void* ptr = allocate(64);
    require(ptr && allocations.load(std::memory_order_relaxed) > 0,
            "allocation watch did not observe a real allocation");
    std::free(ptr);
}
#endif

struct TrapPolicyProbe {
    unsigned calls{};
    keel_trap_kind_t kind{};
};

keel_trap_decision_t inspect_trap(void* arg, const keel_trap_info_t* info, bool holding_lock) {
    auto& probe = *static_cast<TrapPolicyProbe*>(arg);
    require(!holding_lock && !info->holding_shared_lock, "unexpected write lock in TrapInfo");
    require(info->pc_count > 0 && info->pc_count <= 8, "missing or oversized TrapInfo PC snapshot");
    ++probe.calls;
    probe.kind = info->kind;
    return KEEL_TRAP_DECISION_ISOLATE_TASK;
}

int64_t trap_from_local_message(void*) {
    char msg[] = "typed quota trap";
    keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, msg);
    return -1;
}

void test_legacy_trap_out_parameter() {
    int64_t trapped = -1;
    auto body = +[](void* ctx) -> int64_t {
        require(*static_cast<int64_t*>(ctx) == 0, "legacy trap flag was uninitialized in the body");
        return 41;
    };
    require(keel_rt_trap_try_call(body, &trapped, nullptr, nullptr, &trapped) == 41 && trapped == 0,
            "legacy try-call did not return its body's value");
}

void test_typed_fatal_packet(const keel_trap_info_t& info) {
    require(keel_rt_record_fatal_trap("QuotaExceeded", &info, 17, 23),
            "could not publish typed fatal packet");
    const auto* packet = keel_rt_get_fatal_packet();
    require(packet && packet->trap_kind == info.kind && packet->pc_count == info.pc_count &&
            packet->domain_id == 17 && packet->task_id == 23 &&
            std::memcmp(packet->pcs, info.pcs, sizeof(info.pcs)) == 0 &&
            std::strcmp(packet->message, info.message) == 0, "typed fatal packet lost TrapInfo data");
    require(!keel_rt_record_fatal_packet("RuntimeTrap", "second", 0, 0),
            "second fatal packet overwrote first trap");
    keel_rt_mark_fatal_emitted();
    keel_rt_reset_fatal_packet_for_test();
}

void test_trap_info() {
    TrapPolicyProbe probe{};
    keel_trap_info_t info{};
#if defined(__APPLE__) || defined(__GLIBC__)
    AllocationWatch watch;
#endif
    require(!keel_rt_isolate_call(trap_from_local_message, nullptr, inspect_trap, &probe, nullptr, &info),
            "typed trap was not isolated");
    require(probe.calls == 1 && probe.kind == KEEL_TRAP_KIND_QUOTA_EXCEEDED &&
            info.kind == probe.kind && std::strcmp(info.message, "typed quota trap") == 0,
            "typed trap packet did not survive recovery");
    test_typed_fatal_packet(info);

    // A synthetic frame chain on this thread's actual stack exercises the
    // capacity limit even when the optimizer omits callers' frame pointers.
    struct Frame { uintptr_t prev, pc; };
    Frame chain[12]{};
    for (size_t i = 0; i < 11; ++i) {
        chain[i].prev = reinterpret_cast<uintptr_t>(&chain[i + 1]);
        chain[i].pc = 0x100 + i;
    }
    keel_trap_info_t bounded{};
    keel_trap_capture_pcs(&bounded, reinterpret_cast<uintptr_t>(chain), 0xff);
    require(bounded.pc_count == 8 && bounded.pcs[0] == 0xff && bounded.pcs[7] == 0x107,
            "frame-pointer capture did not stop at eight PCs");
    chain[0].prev = UINTPTR_MAX;
    bounded = {};
    keel_trap_capture_pcs(&bounded, reinterpret_cast<uintptr_t>(chain), 0xff);
    require(bounded.pc_count == 1, "frame-pointer capture followed a corrupt link");
    for (uintptr_t fp : {uintptr_t{0}, uintptr_t{8}, UINTPTR_MAX}) {
        bounded = {};
        keel_trap_capture_pcs(&bounded, fp, 0xff);
        require(bounded.pc_count == 1, "frame-pointer capture did not handle an invalid frame");
    }
#if defined(__APPLE__) || defined(__GLIBC__)
    require(allocations.load(std::memory_order_relaxed) == 0, "TrapInfo capture allocated memory");
#endif
}

struct EvidenceBinding {
    keel_evidence_frame_t frame;
    keel_cleanup_node_t cleanup;
};

struct EvidenceProbe {
    TrapPolicyProbe inner;
    int inner_value = 2;
    int outer_value = 1;
};

int64_t trap_with_evidence(void* arg) {
    auto& probe = *static_cast<EvidenceProbe*>(arg);
    EvidenceBinding mem, err, task, ctx;
    keel_error_manager_t manager{inspect_trap, &probe.inner};
    keel_ctx_evidence_t entry{7, &probe.inner_value};
    keel_evidence_mem_push(&mem.frame, &mem.cleanup, &probe.inner_value);
    keel_evidence_err_push(&err.frame, &err.cleanup, &manager);
    keel_evidence_task_push(&task.frame, &task.cleanup, &probe.inner_value);
    keel_evidence_ctx_push(&ctx.frame, &ctx.cleanup, &entry);
    keel_ctx_push(8, &probe.inner_value);
    keel_mem_push(nullptr);
    require(!keel_mem_current() && keel_evidence_task_current() == &probe.inner_value &&
            keel_ctx_get(7) == &probe.inner_value && keel_ctx_get(8) == &probe.inner_value,
            "inner evidence did not shadow the outer scope");
    return trap_from_local_message(nullptr);
}

void test_evidence_frames() {
    constexpr unsigned depth = 192;
    static_assert(sizeof(keel_evidence_frame_t) == 16);
    EvidenceBinding mem[depth], err[depth], task[depth], ctx[depth];
    keel_ctx_evidence_t entries[depth];
    unsigned value = 1;
    EvidenceProbe probe;
    auto* original = keel_cleanup_top();
#if defined(__APPLE__) || defined(__GLIBC__)
    AllocationWatch watch;
#endif
    for (unsigned repeat = 0; repeat < 3; ++repeat) {
        for (unsigned i = 0; i < depth; ++i) {
            entries[i] = {i, &value};
            keel_evidence_mem_push(&mem[i].frame, &mem[i].cleanup, &value);
            keel_evidence_err_push(&err[i].frame, &err[i].cleanup, nullptr);
            keel_evidence_task_push(&task[i].frame, &task[i].cleanup, &value);
            keel_evidence_ctx_push(&ctx[i].frame, &ctx[i].cleanup, &entries[i]);
        }
        require(keel_mem_current() == &value && keel_ctx_get(0) == &value &&
                keel_evidence_task_current() == &value, "deep stack evidence lookup failed");
        for (unsigned i = depth; i-- > 0;) {
            keel_evidence_ctx_pop(&ctx[i].frame, &ctx[i].cleanup);
            keel_evidence_task_pop(&task[i].frame, &task[i].cleanup);
            keel_evidence_err_pop(&err[i].frame, &err[i].cleanup);
            keel_evidence_mem_pop(&mem[i].frame, &mem[i].cleanup);
        }
        for (unsigned i = 0; i < 128; ++i) keel_mem_push(&value);
        for (unsigned i = 0; i < 256; ++i) keel_ctx_push(i, &value);
        for (unsigned i = 0; i < 32; ++i) keel_err_mgr_push(nullptr, nullptr);
        require(keel_mem_current() == &value && keel_ctx_get(0) == &value, "legacy evidence lookup failed");
        for (unsigned i = 0; i < 32; ++i) keel_err_mgr_pop();
        for (unsigned i = 256; i-- > 0;) keel_ctx_pop(i);
        for (unsigned i = 0; i < 128; ++i) keel_mem_pop();
    }

    keel_mem_push(&probe.outer_value);
    keel_ctx_push(7, &probe.outer_value);
    keel_evidence_task_push(&task[0].frame, &task[0].cleanup, &probe.outer_value);
    auto* outer = keel_cleanup_top();
    TrapPolicyProbe boundary{};
    keel_trap_info_t info{};
    require(!keel_rt_isolate_call(trap_with_evidence, &probe, inspect_trap, &boundary, nullptr, &info) &&
            probe.inner.calls == 1 && boundary.calls == 0, "scoped ErrorManager did not decide");
    require(keel_cleanup_top() == outer && keel_mem_current() == &probe.outer_value &&
            keel_ctx_get(7) == &probe.outer_value && !keel_ctx_get(8) &&
            keel_evidence_task_current() == &probe.outer_value,
            "trap did not restore all outer evidence slots");
    keel_evidence_task_pop(&task[0].frame, &task[0].cleanup);
    keel_ctx_pop(7);
    keel_mem_pop();
    require(keel_cleanup_top() == original, "evidence left stale cleanup nodes");
#if defined(__APPLE__) || defined(__GLIBC__)
    require(allocations.load(std::memory_order_relaxed) == 0, "evidence hot path allocated memory");
#endif
}

void check_packet(const keel_crash_packet_t& packet, keel_crash_carrier_kind_t carrier) {
    require(packet.magic == KEEL_CRASH_PACKET_MAGIC &&
            packet.version == KEEL_CRASH_PACKET_VERSION, "wrong packet header");
    require(packet.carrier_kind == carrier, "wrong carrier kind");
    require(packet.thread_id && packet.timestamp_ns && packet.module_base, "missing native metadata");
    require(packet.frame_count > 0 && packet.frame_count <= KEEL_CRASH_MAX_FRAMES, "missing PCs");
    for (size_t i = 0; i < packet.frame_count; ++i) require(packet.frames[i] != 0, "zero PC");
}
}

// Keep the capture's immediate caller recognizable in both symbols and DWARF.
// The volatile check also prevents a tail call from removing this frame.
extern "C"
#if defined(_MSC_VER)
__declspec(noinline)
#else
__attribute__((noinline))
#endif
void rt_debug_capture_site(keel_crash_packet_t* packet, const char* kind, const char* message) {
#if defined(__APPLE__) || defined(__GLIBC__)
    AllocationWatch watch;
#endif
    keel_debug_capture_packet(packet, kind, message);
    const volatile uint32_t* magic = &packet->magic;
    require(*magic == KEEL_CRASH_PACKET_MAGIC, "capture did not fill the packet");
#if defined(__APPLE__) || defined(__GLIBC__)
    require(allocations.load(std::memory_order_relaxed) == 0, "capture allocated heap memory");
#endif
}

extern "C"
#if defined(_MSC_VER)
__declspec(noinline)
#else
__attribute__((noinline))
#endif
void rt_debug_capture_site_v2(keel_crash_packet_v2_t* packet) {
#if defined(__APPLE__) || defined(__GLIBC__)
    AllocationWatch watch;
#endif
    keel_debug_capture_packet_v2(packet, "VirtualTrap", "v2 crash");
    const volatile uint32_t* magic = &packet->magic;
    require(*magic == KEEL_CRASH_PACKET_MAGIC, "v2 capture did not fill the packet");
#if defined(__APPLE__) || defined(__GLIBC__)
    require(allocations.load(std::memory_order_relaxed) == 0, "v2 capture allocated heap memory");
#endif
}

namespace {
void capture_virtual(void* arg) {
    auto* packet = static_cast<keel_crash_packet_t*>(arg);
    rt_debug_capture_site(packet, "VirtualTrap", "worker crash");
    const auto current = keel_current_carrier();
    require(packet->task_id == reinterpret_cast<uintptr_t>(current.carrier), "wrong live task ID");
    keel_coro_yield();
    keel_crash_packet_t resumed{};
    rt_debug_capture_site(&resumed, nullptr, nullptr);
    require(resumed.task_id == packet->task_id && resumed.domain_id == packet->domain_id,
            "task identity changed across a yield");
}

using Wire = std::array<uint8_t, KEEL_CRASH_PACKET_WIRE_SIZE>;

template <size_t Size>
void replace_checksum(std::array<uint8_t, Size>& wire) {
    // Independent CRC reference, using the reversed polynomial one input bit at a time.
    uint32_t crc = UINT32_MAX;
    for (size_t i = 0; i < wire.size() - 4; ++i) {
        for (unsigned bit = 0; bit < 8; ++bit) {
            const bool mix = ((crc ^ (wire[i] >> bit)) & 1u) != 0;
            crc >>= 1;
            if (mix) crc ^= 0xedb88320u;
        }
    }
    for (size_t i = 0; i < 4; ++i) wire[wire.size() - 4 + i] = static_cast<uint8_t>(~crc >> (8 * i));
}

void test_wire(const keel_crash_packet_t& packet) {
    Wire wire{};
    require(keel_debug_packet_encode(&packet, wire.data(), wire.size()), "encode failed");
    require(std::memcmp(wire.data(), "KEEL\1\0\0\0", 8) == 0, "wrong wire magic or version");
    Wire reference = wire;
    replace_checksum(reference);
    require(reference == wire, "wire checksum differs from reference");

    keel_crash_packet_t decoded{};
    require(keel_debug_packet_decode(&decoded, wire.data(), wire.size()), "decode failed");
    require(std::memcmp(&packet, &decoded, sizeof(packet)) == 0, "packet round trip changed fields");
    Wire encoded_again{};
    require(keel_debug_packet_encode(&decoded, encoded_again.data(), encoded_again.size()) &&
            encoded_again == wire, "wire round trip changed bytes");
    require(!keel_debug_packet_encode(&packet, wire.data(), wire.size() - 1), "short output accepted");
    require(!keel_debug_packet_decode(&decoded, wire.data(), wire.size() - 1), "short input accepted");

    Wire damaged = wire;
    damaged[112] ^= 1;
    require(!keel_debug_packet_decode(&decoded, damaged.data(), damaged.size()), "damaged checksum accepted");
    for (size_t field : {0u, 4u, 32u, 36u}) {
        damaged = wire;
        damaged[field] = 0xff;
        replace_checksum(damaged);
        require(!keel_debug_packet_decode(&decoded, damaged.data(), damaged.size()),
                "invalid header accepted with a valid checksum");
    }
    require(std::memcmp(&packet, &decoded, sizeof(packet)) == 0, "failed decode changed output");
}

using WireV2 = std::array<uint8_t, KEEL_CRASH_PACKET_V2_WIRE_SIZE>;
static_assert(WireV2{}.size() == 4740);

void test_v2_golden_wire() {
    keel_crash_packet_v2_t packet{};
    packet.magic = KEEL_CRASH_PACKET_MAGIC;
    packet.version = KEEL_CRASH_PACKET_V2_VERSION;
    packet.domain_id = 0x0807060504030201;
    packet.frame_count = 1;
    packet.kind[0] = 'K';
    packet.image_count = 1;
    packet.images[0].image_id = 9;
    packet.images[0].flags = KEEL_DEBUG_IMAGE_MAIN;
    packet.images[0].base_addr = 0x0200;
    packet.images[0].size = 0x100;
    packet.images[0].name[0] = 'N';
    packet.images[0].build_id[0] = 'a';
    packet.frames[0] = {0x0223, 0x23, 9, 0};
    packet.module_base = 0x0200;

    WireV2 expected{};
    std::memcpy(expected.data(), "KEEL\2\0\0\0", 8);
    for (uint8_t i = 1; i <= 8; ++i) expected[7 + i] = i;
    expected[36] = 1;
    expected[48] = 'K';
    expected[368] = 1;
    expected[376] = 9;
    expected[380] = 1;
    expected[385] = 2;
    expected[393] = 1;
    expected[408] = 'N';
    expected[536] = 'a';
    expected[3960] = 0x23;
    expected[3961] = 2;
    expected[3968] = 0x23;
    expected[3976] = 9;
    expected[4729] = 2;
    replace_checksum(expected);
    WireV2 wire{};
    require(keel_debug_packet_v2_encode(&packet, wire.data(), wire.size()) && wire == expected,
            "v2 wire format changed");
}

#if !defined(_WIN32)
template <size_t Size>
int run_crash_child(void (*body)(const char*), std::array<uint8_t, Size>& wire) {
    char path[] = "/tmp/keel-rt-debug-XXXXXX";
    int fd = mkstemp(path);
    require(fd >= 0 && close(fd) == 0, "could not create crash output");
    pid_t child = fork();
    require(child >= 0, "fork failed");
    if (child == 0) {
        rlimit limit{0, 0};
        if (setrlimit(RLIMIT_CORE, &limit) != 0) _Exit(2);
        body(path);
        _Exit(3);
    }
    int status = 0;
    require(waitpid(child, &status, 0) == child, "waitpid failed");
    FILE* file = std::fopen(path, "rb");
    require(file != nullptr, "crash did not create a packet");
    const auto bytes = std::fread(wire.data(), 1, wire.size(), file);
    const auto trailing = std::fgetc(file);
    std::fclose(file);
    require(unlink(path) == 0, "could not remove crash packet");
    require(bytes == wire.size() && trailing == EOF, "crash packet has the wrong size");
    return status;
}

void* signal_in_active_async_frame(void*) {
    keel_async_frame_hdr_t frame{};
    keel_async_frame_push(&frame, "fault", 32);
    constexpr auto invalid = uintptr_t{0xdeadbeef};
    frame.parent = reinterpret_cast<keel_async_frame_hdr_t*>(invalid);
    auto* carrier = keel_carrier_bound();
    require(carrier != nullptr, "test needs a bound cleanup slot");
    *keel_carrier_cleanup_slot(carrier) = reinterpret_cast<keel_cleanup_node_t*>(invalid);

    require(raise(SIGSEGV) == 0, "raise failed");
    return nullptr;
}

void check_worker_altstack() {
    stack_t stack{};
    require(sigaltstack(nullptr, &stack) == 0 && !(stack.ss_flags & SS_DISABLE),
            "crash worker has no alternate stack");
    auto* carrier = keel_carrier_bound();
    keel_debug_prepare_thread_stack();
    stack_t repeat{};
    require(sigaltstack(nullptr, &repeat) == 0 && repeat.ss_sp == stack.ss_sp &&
            repeat.ss_size == stack.ss_size && keel_carrier_bound() == carrier,
            "repeated stack preparation changed the worker stack or carrier");
}

void signal_on_carrier(void*) {
    check_worker_altstack();
    auto* scheduler = keel_sl_sched_create_local(1);
    require(scheduler &&
            keel_sl_sched_spawn(scheduler, signal_in_active_async_frame, nullptr) == KEEL_SPAWN_OK,
            "could not start stackless fault fixture");
    keel_sl_sched_wait_idle(scheduler, 0);
}

void run_signal_fixture(const char* path) {
    require(keel_debug_install_crash_handlers(path), "could not install carrier crash handlers");
    auto* workers = keel_ws_sched_create(1, 1);
    require(workers &&
            keel_ws_sched_spawn(workers, signal_on_carrier, nullptr) == KEEL_SPAWN_OK,
            "could not start crash worker");
    keel_ws_sched_wait_idle(workers, keel_monotonic_now_ns() + UINT64_C(5000000000));
}

void run_stackless_signal_fixture(const char* path) {
    require(keel_debug_install_crash_handlers(path), "could not install stackless crash handlers");
    auto* scheduler = keel_sl_sched_create(1, 1);
    auto fault = +[](void*) -> void* {
        check_worker_altstack();
        require(raise(SIGSEGV) == 0, "stackless worker raise failed");
        return nullptr;
    };
    require(scheduler && keel_sl_sched_spawn(scheduler, fault, nullptr) == KEEL_SPAWN_OK,
            "could not spawn threaded stackless fault fixture");
    keel_sl_sched_wait_idle(scheduler, 0);
}

void* trap_in_active_async_frame(void*) {
    keel_async_frame_hdr_t frame{};
    keel_async_frame_push(&frame, "trap", 32);
    keel_async_frame_set_point(&frame, 17);
    keel_cleanup_node_t defer{}, using_slot{};
    keel_cleanup_push(&defer, KEEL_CLEANUP_KIND_DEFER, nullptr, nullptr);
    keel_cleanup_push(&using_slot, KEEL_CLEANUP_KIND_USING, nullptr, nullptr);
    keel_current_frame()->shared_write_lock_depth = 1;
    keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, "fatal quota trap");
    return nullptr;
}

void run_trap_fixture(const char* path) {
    require(setenv("KEEL_CRASH_OUT", path, 1) == 0, "could not set crash output environment");
    keel_rt_domain_boot();
    auto* scheduler = keel_sl_sched_create_local(1);
    require(scheduler &&
            keel_sl_sched_spawn(scheduler, trap_in_active_async_frame, nullptr) == KEEL_SPAWN_OK,
            "could not start controlled trap fixture");
    keel_sl_sched_wait_idle(scheduler, 0);
}

template <bool TrapWriter, bool TrapContender>
void run_competing_crashes(const char* path) {
    alarm(5);
    require(keel_debug_install_crash_handlers(path), "could not install competing crash handlers");
    std::thread contender([] {
        const timespec pause{0, 1000000};
        while (split_crash_write.load(std::memory_order_acquire) != 2)
            nanosleep(&pause, nullptr);
        split_crash_write.store(3, std::memory_order_release);
        if constexpr (TrapContender) keel_rt_fatal_trap("competing fatal trap");
        raise(SIGBUS);
    });
    split_crash_write.store(1, std::memory_order_release);
    if constexpr (TrapWriter) keel_rt_fatal_trap("first fatal trap");
    raise(SIGABRT);
    contender.join();
}

void test_competing_crashes() {
    WireV2 signal{};
    keel_crash_packet_v2_t crash{};
    int status = run_crash_child(run_competing_crashes<false, false>, signal);
    require(WIFSIGNALED(status) &&
            (WTERMSIG(status) == SIGABRT || WTERMSIG(status) == SIGBUS) &&
            keel_debug_packet_v2_decode(&crash, signal.data(), signal.size()) &&
            std::strcmp(crash.kind, "SIGABRT") == 0, "concurrent signal truncated the first packet");

    status = run_crash_child(run_competing_crashes<false, true>, signal);
    require(((WIFSIGNALED(status) && WTERMSIG(status) == SIGABRT) ||
             (WIFEXITED(status) && WEXITSTATUS(status) == 101)) &&
            keel_debug_packet_v2_decode(&crash, signal.data(), signal.size()) &&
            std::strcmp(crash.kind, "SIGABRT") == 0, "concurrent fatal trap truncated the signal packet");

    std::array<uint8_t, KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE> trap{};
    keel_fatal_trap_packet_v1_t fatal{};
    status = run_crash_child(run_competing_crashes<true, false>, trap);
    require(((WIFSIGNALED(status) && WTERMSIG(status) == SIGBUS) ||
             (WIFEXITED(status) && WEXITSTATUS(status) == 101)) &&
            keel_debug_fatal_trap_packet_decode(&fatal, trap.data(), trap.size()) &&
            std::strcmp(fatal.crash.message, "first fatal trap") == 0,
            "concurrent signal truncated the fatal trap packet");
}

void test_crash_handlers() {
    WireV2 signal{};
    for (auto fixture : {run_signal_fixture, run_stackless_signal_fixture}) {
        int status = run_crash_child(fixture, signal);
        require(WIFSIGNALED(status) && WTERMSIG(status) == SIGSEGV, "original signal status was lost");
        keel_crash_packet_v2_t crash{};
        require(keel_debug_packet_v2_decode(&crash, signal.data(), signal.size()) &&
                std::strcmp(crash.kind, "SIGSEGV") == 0 && crash.frame_count == 1 &&
                crash.frames[0].pc && crash.image_count, "signal packet is invalid or incomplete");
    }

    std::array<uint8_t, KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE> trap{};
    int status = run_crash_child(run_trap_fixture, trap);
    require(WIFEXITED(status) && WEXITSTATUS(status) == 101, "controlled trap exit status was lost");
    auto reference = trap;
    replace_checksum(reference);
    keel_fatal_trap_packet_v1_t fatal{};
    require(std::memcmp(trap.data(), "TRAP\1\0\0\0", 8) == 0 && trap == reference &&
            keel_debug_fatal_trap_packet_decode(&fatal, trap.data(), trap.size()),
            "controlled trap packet is invalid");
    require(fatal.summary.trap_kind == KEEL_TRAP_KIND_QUOTA_EXCEEDED &&
            fatal.summary.cleanup_depth == 2 && fatal.summary.cleanup_top_kind == KEEL_CLEANUP_KIND_USING &&
            fatal.summary.holding_shared_lock == 1 && fatal.summary.async_site_id == 17 &&
            fatal.summary.flight_seq == 0 && fatal.crash.image_count && fatal.crash.frame_count &&
            std::strcmp(fatal.crash.message, "fatal quota trap") == 0,
            "controlled trap did not retain its pre-unwind state");
}
#endif

void test_images_and_v2() {
    constexpr uint64_t kAlphaBase = UINT64_C(0x700000000000);
    constexpr uint64_t kBetaBase = UINT64_C(0x700010000000);
    require(keel_debug_register_image("libalpha.dylib", kAlphaBase, UINT64_C(0x10000),
                                      "ALPHA-BUILD-ID"),
            "could not register the first image");
    require(keel_debug_register_image("libbeta.dylib", kBetaBase, UINT64_C(0x8000), "BETA-BUILD-ID"),
            "could not register the second image");
    require(keel_debug_register_image("libalpha.dylib", kAlphaBase, UINT64_C(0x10000),
                                      "ALPHA-BUILD-ID"),
            "re-registering an identical image failed");

    std::array<keel_debug_image_record_t, KEEL_CRASH_MAX_IMAGES> images{};
    const size_t count = keel_debug_snapshot_images(images.data(), images.size());
    require(count >= 2 && count <= KEEL_CRASH_MAX_IMAGES, "image snapshot count is wrong");
    uint32_t alpha_id = 0;
    uint32_t beta_id = 0;
    uint32_t main_id = 0;
    bool found_main = false;
    for (size_t index = 0; index < count; ++index) {
        if (std::strcmp(images[index].name, "libalpha.dylib") == 0) {
            alpha_id = images[index].image_id;
            require(images[index].base_addr == kAlphaBase &&
                        std::strcmp(images[index].build_id, "ALPHA-BUILD-ID") == 0,
                    "first image snapshot lost its identity");
        } else if (std::strcmp(images[index].name, "libbeta.dylib") == 0) {
            beta_id = images[index].image_id;
        } else if (images[index].flags & KEEL_DEBUG_IMAGE_MAIN) {
            main_id = images[index].image_id;
            found_main = true;
        }
    }
    require(alpha_id && beta_id && alpha_id != beta_id, "registered image ids are missing");
    require(found_main && main_id, "loader discovery did not register the main executable");

    keel_crash_packet_v2_t packet{};
    rt_debug_capture_site_v2(&packet);
    require(packet.magic == KEEL_CRASH_PACKET_MAGIC &&
                packet.version == KEEL_CRASH_PACKET_V2_VERSION,
            "wrong v2 packet header");
    require(packet.image_count >= 3 && packet.image_count <= KEEL_CRASH_MAX_IMAGES,
            "v2 packet lost registered images");
    require(packet.frame_count > 0, "v2 packet captured no frames");
    require(packet.frames[0].image_id == main_id && packet.frames[0].rel_addr > 0 &&
                packet.frames[0].pc == packet.module_base + packet.frames[0].rel_addr,
            "v2 frame was not resolved against the main image");

    char report[32768];
    const size_t report_size = keel_debug_format_packet_v2(&packet, report, sizeof(report));
    require(report_size > 0 && std::strstr(report, "VirtualTrap: v2 crash") &&
                std::strstr(report, "libalpha.dylib") && std::strstr(report, "libbeta.dylib") &&
                std::strstr(report, "+0x"),
            "v2 formatted report is incomplete");
    require(keel_debug_format_packet_v2(&packet, nullptr, 0) == report_size,
            "v2 truncated formatting returned the wrong length");

    // Resolve a synthetic PC in the second image independently of the loader.
    packet.frames[0].pc = kAlphaBase + UINT64_C(0x1234);
    packet.frames[0].rel_addr = UINT64_C(0x1234);
    packet.frames[0].image_id = alpha_id;
    require(keel_debug_format_packet_v2(&packet, report, sizeof(report)) > 0 &&
                std::strstr(report, "libalpha.dylib+0x1234"),
            "v2 did not format a module-relative frame");

    WireV2 wire{};
    require(keel_debug_packet_v2_encode(&packet, wire.data(), wire.size()), "v2 encode failed");
    require(std::memcmp(wire.data(), "KEEL\2\0\0\0", 8) == 0, "wrong v2 wire magic or version");
    keel_crash_packet_v2_t decoded{};
    require(keel_debug_packet_v2_decode(&decoded, wire.data(), wire.size()), "v2 decode failed");
    require(std::memcmp(&packet, &decoded, sizeof(packet)) == 0, "v2 packet round trip changed fields");
    WireV2 again{};
    require(keel_debug_packet_v2_encode(&decoded, again.data(), again.size()) && again == wire,
            "v2 wire round trip changed bytes");
    require(!keel_debug_packet_v2_decode(&decoded, wire.data(), wire.size() - 1),
            "short v2 input accepted");
    WireV2 damaged = wire;
    damaged[96] ^= 1;
    require(!keel_debug_packet_v2_decode(&decoded, damaged.data(), damaged.size()),
            "damaged v2 checksum accepted");
}

void test_symbols(keel_crash_packet_t packet, const char* debug_object, const char* stripped_object) {
    char frame[1024];
#if !defined(_WIN32)
    require(keel_debug_symbolize_frame(&packet, 0, nullptr, frame, sizeof(frame)) > 0 &&
            std::strstr(frame, "<unknown>") == nullptr, "live frame lacks a symbol or module");
#endif
    char report[32768];
    require(keel_debug_format_packet(&packet, nullptr, report, sizeof(report)) > 0 &&
            std::strstr(report, "VirtualTrap: worker crash") && std::strstr(report, "carrier=vthread") &&
            std::strstr(report, "#0 0x"), "formatted report is incomplete");
    char tiny[2];
    require(keel_debug_format_packet(&packet, nullptr, tiny, sizeof(tiny)) ==
            keel_debug_format_packet(&packet, nullptr, nullptr, 0) && tiny[1] == '\0',
            "truncated formatting returned the wrong length");

    // Keep the PC relative to the original image, but force a different load
    // address so a process-local lookup cannot satisfy the offline assertions.
    const uint64_t offset = packet.frames[0] - packet.module_base;
    require(offset < UINT64_C(0x10000000), "first captured frame is outside the test executable");
    packet.module_base += UINT64_C(0x100000000);
    packet.frames[0] = packet.module_base + offset;
    const keel_debug_image_t missing{"/no-such-image/test_rt_debug", offset + 1};
    require(keel_debug_symbolize_frame(&packet, 0, &missing, frame, sizeof(frame)) > 0 &&
            std::strncmp(frame, "test_rt_debug+0x", 16) == 0, "offline module fallback failed");
    const keel_debug_image_t outside{missing.path, 1};
    require(keel_debug_symbolize_frame(&packet, 0, &outside, frame, sizeof(frame)) > 0 &&
            std::strncmp(frame, "<unknown>+0x", 12) == 0, "frame outside the image was misattributed");

    if (debug_object && *debug_object) {
        const keel_debug_image_t image{debug_object, offset + 1};
        require(keel_debug_symbolize_frame(&packet, 0, &image, frame, sizeof(frame)) > 0 &&
                std::strstr(frame, "rt_debug_capture_site") && std::strstr(frame, "test_rt_debug.cpp:"),
                "offline symbolizer did not resolve the captured DWARF call site");
        std::printf("Offline DWARF: %s\n", frame);
    }
    if (stripped_object && *stripped_object) {
        const keel_debug_image_t image{stripped_object, offset + 1};
        // A symbolizer may find an external debug object that matches a
        // stripped executable. The missing-image case above tests fallback.
        require(keel_debug_symbolize_frame(&packet, 0, &image, frame, sizeof(frame)) > 0 &&
                std::strstr(frame, "+0x"),
                "stripped executable did not produce a usable module or symbol");
        std::printf("Stripped image: %s\n", frame);
    }
}
}

int main(int argc, char** argv) {
#if defined(__APPLE__) || defined(__GLIBC__)
    verify_allocation_watch();
#endif

    // Exercise a fresh OS thread before any runtime or debug key is initialized.
    keel_crash_packet_t first{};
    std::thread cold([&] { rt_debug_capture_site(&first, nullptr, nullptr); });
    cold.join();
    check_packet(first, KEEL_CRASH_CARRIER_OS);
    require(!first.task_id && !first.domain_id && !first.kind[0] && !first.message[0],
            "cold native capture has unexpected runtime context");

    require(keel_debug_prepare_thread(), "could not prepare native thread");
    test_trap_info();
    test_legacy_trap_out_parameter();
    test_evidence_frames();
    keel_domain_t domain{};
    keel_domain_boot(&domain, 42, 1 << 20, 1);
    auto* frame = keel_current_frame();
    auto* prior_domain = frame->domain;
    frame->domain = &domain;

    char oversized[300];
    std::memset(oversized, 'x', sizeof(oversized) - 1);
    oversized[sizeof(oversized) - 1] = '\0';
    keel_fatal_crash_packet_t native{};
    rt_debug_capture_site(&native, oversized, oversized);
    check_packet(native, KEEL_CRASH_CARRIER_OS);
    require(native.thread_id != first.thread_id && native.domain_id == 42 && !native.task_id,
            "wrong prepared native identity");
    require(std::strlen(native.kind) == sizeof(native.kind) - 1 &&
            std::strlen(native.message) == sizeof(native.message) - 1, "capture did not bound text");

    keel_crash_packet_t virtual_packet{};
    auto* mgr = keel_ws_sched_create(2, 4);
    require(mgr, "could not create WorkStealingTaskMgr");
    require(keel_ws_sched_spawn(mgr, capture_virtual, &virtual_packet) == KEEL_SPAWN_OK,
            "could not spawn a virtual thread");
    require(keel_ws_sched_wait_idle(mgr, keel_monotonic_now_ns() + UINT64_C(5000000000)),
            "virtual thread did not complete");
    keel_ws_sched_destroy(mgr);
    frame->domain = prior_domain;
    keel_domain_shutdown(&domain);

    check_packet(virtual_packet, KEEL_CRASH_CARRIER_VTHREAD);
    require(virtual_packet.domain_id == 42 && virtual_packet.thread_id != native.thread_id &&
            virtual_packet.task_id != 0, "wrong virtual-thread identity");
    test_wire(native);
    test_wire(virtual_packet);
    test_images_and_v2();
    test_v2_golden_wire();
#if !defined(_WIN32)
    test_crash_handlers();
    test_competing_crashes();
#endif
    test_symbols(virtual_packet, argc > 1 ? argv[1] : nullptr, argc > 2 ? argv[2] : nullptr);
    std::puts("rt_debug PASS");
}
