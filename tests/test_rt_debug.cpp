#include "keel/runtime/rt_debug.h"
#include "keel/runtime/rt_internal.h"

#include <array>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <thread>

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
#if defined(_MSC_VER)
__declspec(noinline)
#else
__attribute__((noinline))
#endif
extern "C" void rt_debug_capture_site(keel_crash_packet_t* packet, const char* kind, const char* message) {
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

void replace_checksum(Wire& wire) {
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
    test_symbols(virtual_packet, argc > 1 ? argv[1] : nullptr, argc > 2 ? argv[2] : nullptr);
    std::puts("rt_debug PASS");
}
