#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_http_tls.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"

#include <array>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <thread>

#if defined(__APPLE__)
#include <mach/mach.h>
#endif

#ifndef __has_feature
#define __has_feature(feature) 0
#endif
#if !defined(_WIN32) && (__has_feature(address_sanitizer) || defined(__SANITIZE_ADDRESS__))
#define KEEL_TEST_ASAN_HEAP_HOOKS 1
#include <atomic>
#include <sanitizer/allocator_interface.h>
#endif

namespace {

void check(bool condition, const char* message) {
    if (condition) return;
    std::fprintf(stderr, "%s\n", message);
    std::abort();
}

#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
static_assert(std::atomic<bool>::is_always_lock_free && std::atomic<size_t>::is_always_lock_free);
std::atomic<bool> count_heap_calls{false};
std::atomic<size_t> allocations{0};
std::atomic<size_t> frees{0};

void SANITIZER_CDECL on_allocation(const volatile void* ptr, size_t) {
    if (ptr && count_heap_calls.load(std::memory_order_relaxed)) allocations.fetch_add(1, std::memory_order_relaxed);
}

void SANITIZER_CDECL on_free(const volatile void* ptr) {
    if (ptr && count_heap_calls.load(std::memory_order_relaxed)) frees.fetch_add(1, std::memory_order_relaxed);
}

void start_counting_heap_calls() {
    allocations.store(0, std::memory_order_relaxed);
    frees.store(0, std::memory_order_relaxed);
    count_heap_calls.store(true, std::memory_order_relaxed);
}
#endif

void* address(int64_t handle) { return reinterpret_cast<void*>(static_cast<intptr_t>(handle)); }

class ScopedArena {
public:
    ScopedArena() : arena(keel_chunk_mgr_create(KEEL_CHUNK_SIZE)) {
        check(arena, "create request arena");
        keel_mem_push(arena);
    }

    ~ScopedArena() {
        keel_mem_pop();
        keel_chunk_mgr_dispose(arena);
    }

    ScopedArena(const ScopedArena&) = delete;
    ScopedArena& operator=(const ScopedArena&) = delete;

    bool owns(const void* ptr) const { return ptr && keel_chunk_from_ptr(ptr) == arena->chunk; }

    keel_chunk_mgr_t* const arena;
};

struct AuditBaseline {
    int64_t bytes = keel_rt_audit_live_bytes();
    int64_t handles = keel_rt_audit_live_handles();
    int64_t attempts = keel_rt_audit_alloc_total();

    void check_live(const char* message) const {
        check(keel_rt_audit_live_bytes() == bytes && keel_rt_audit_live_handles() == handles, message);
    }
};

void test_audit_live_heap() {
    const AuditBaseline baseline;
    const auto bytes = keel_bytes_create(0);
    check(bytes && keel_rt_audit_live_handles() == baseline.handles + 1 &&
              keel_rt_audit_live_bytes() > baseline.bytes, "an undestroyed empty Bytes owns a heap handle");
    const AuditBaseline bytes_header;
    check(keel_bytes_reserve(bytes, 128) &&
              keel_rt_audit_live_bytes() == bytes_header.bytes + keel_bytes_capacity(bytes) &&
              keel_rt_audit_live_handles() == bytes_header.handles, "Bytes reserve charges its exact capacity");

    const AuditBaseline before_vec;
    const auto vec = keel_typed_buf_create(64, 64, 0);
    check(vec && keel_rt_audit_live_handles() == before_vec.handles + 1 &&
              keel_rt_audit_live_bytes() > before_vec.bytes, "an undestroyed empty Vec owns a heap handle");
    const AuditBaseline vec_header;
    check(keel_typed_buf_reserve(vec, 2) && keel_typed_buf_reserve(vec, 3) &&
              keel_rt_audit_live_bytes() == vec_header.bytes + 64 * keel_typed_buf_cap(vec) &&
              keel_rt_audit_live_handles() == vec_header.handles, "Vec growth charges only its current capacity");
    keel_typed_buf_destroy(vec);
    before_vec.check_live("destroying Vec leaves only the deliberately live Bytes");
    keel_bytes_destroy(bytes);
    baseline.check_live("destroying Bytes and Vec restores both counters");

    keel_map_i64_t map;
    keel_map_i64_init(&map, 0);
    for (int64_t i = 0; i < 40; ++i) check(keel_map_i64_put(&map, i, i), "grow heap hash map");
    check(keel_rt_audit_live_handles() == baseline.handles + 1 &&
              keel_rt_audit_live_bytes() - baseline.bytes == static_cast<int64_t>(map.cap) * 17,
          "a live hash map owns one handle, two word arrays, and one state array");
    keel_map_i64_free(&map);
    baseline.check_live("destroying the hash map restores both counters");

    const auto buf = keel_buf_new();
    check(buf && keel_rt_audit_live_handles() == baseline.handles + 1 &&
              keel_rt_audit_live_bytes() > baseline.bytes, "string buffer owns header and text storage");
    const AuditBaseline before_growth;
    const std::string text(128, 'k');
    check(keel_buf_push_str_r(buf, text.c_str()) == 0 && keel_rt_audit_live_bytes() > before_growth.bytes,
          "growing a string buffer increases live bytes");
    keel_buf_free(buf);
    baseline.check_live("destroying the grown string buffer restores both counters");
}

void test_audit_oom() {
    const AuditBaseline baseline;
    keel_rt_audit_oom_arm(0);
    check(!keel_bytes_create(32) && keel_rt_audit_oom_hits() == 1 &&
              keel_rt_audit_alloc_total() == baseline.attempts + 1, "arm(0) fails the Bytes header");
    baseline.check_live("an injected header failure owns no heap storage");

    for (const auto create : {keel_bytes_create, +[](int64_t cap) { return keel_typed_buf_create(8, 8, cap); }}) {
        const AuditBaseline before;
        keel_rt_audit_oom_arm(1);
        check(keel_rt_audit_oom_hits() == 0 && !create(32) && keel_rt_audit_oom_hits() == 1 &&
                  keel_rt_audit_alloc_total() == before.attempts + 2, "the second attempt fails payload allocation");
        before.check_live("payload allocation failure rolls back the header");
    }

    keel_map_i64_t map;
    keel_map_i64_init(&map, 0);
    const AuditBaseline before_map;
    keel_rt_audit_oom_arm(2);
    check(!keel_map_i64_put(&map, 1, 2) && keel_rt_audit_oom_hits() == 1 &&
              keel_rt_audit_alloc_total() == before_map.attempts + 3, "arm(2) fails the third map allocation");
    check(!map.cap && !map.len, "the failed map stays empty");
    before_map.check_live("map allocation failure rolls back both word arrays");
    check(keel_map_i64_put(&map, 1, 2) && keel_rt_audit_oom_hits() == 1, "the injected failure is one-shot");
    keel_map_i64_free(&map);

    const auto bytes = keel_bytes_from_str("k");
    const auto buf = keel_buf_new();
    check(bytes && buf, "create buffers before injecting OOM into growth");
    const AuditBaseline before_reserve;
    const auto bytes_data = keel_bytes_data(bytes);
    keel_rt_audit_oom_arm(0);
    check(keel_bytes_reserve(bytes, 0) && !keel_bytes_reserve(bytes, 128) &&
              keel_rt_audit_oom_hits() == 1 && keel_rt_audit_alloc_total() == before_reserve.attempts + 1 &&
              keel_bytes_data(bytes) == bytes_data && keel_bytes_capacity(bytes) == 1 && keel_bytes_at(bytes, 0) == 'k',
          "no-op reserve consumes no attempt and failed growth preserves the Bytes");
    before_reserve.check_live("failed realloc preserves the exact live footprint");

    const std::string text(128, 'k');
    keel_buf_push_str(buf, "prefix");
    keel_rt_audit_oom_arm(0);
    check(keel_buf_push_str_r(buf, text.c_str()) == -1 && keel_rt_audit_oom_hits() == 1 &&
              std::strcmp(keel_buf_as_str(buf), "prefix") == 0, "failed string growth preserves its contents");
    before_reserve.check_live("failed string growth keeps both counters");

    keel_rt_audit_oom_arm(0);
    {
        ScopedArena arena;
        const AuditBaseline scoped;
        check(keel_bytes_create(80) && keel_typed_buf_create(64, 64, 8) && keel_buf_new() &&
                  keel_rt_audit_alloc_total() == scoped.attempts && keel_rt_audit_oom_hits() == 0,
              "arena allocation bypasses heap accounting and injection");
        scoped.check_live("arena storage leaves both live heap counters unchanged");
    }
    keel_rt_audit_oom_disarm();
    check(keel_bytes_reserve(bytes, 128) && keel_buf_push_str_r(buf, text.c_str()) == 0 &&
              keel_rt_audit_oom_hits() == 0, "disarm cancels a pending failure");
    keel_bytes_destroy(bytes);
    keel_buf_free(buf);
    baseline.check_live("all OOM and recovery paths restore the original heap baseline");
}

void test_audit_concurrent_oom() {
    const AuditBaseline baseline;
    std::array<int64_t, 8> handles{};
    std::array<std::thread, handles.size()> threads;
    keel_rt_audit_oom_arm(2);
    for (size_t i = 0; i < handles.size(); ++i) {
        threads[i] = std::thread([&handles, i] { handles[i] = keel_bytes_create(0); });
    }
    for (auto& thread : threads) thread.join();
    int64_t successes = 0;
    for (auto handle : handles) successes += handle != 0;
    check(successes == 7 && keel_rt_audit_oom_hits() == 1 &&
              keel_rt_audit_alloc_total() == baseline.attempts + 8 &&
              keel_rt_audit_live_handles() == baseline.handles + successes,
          "concurrent allocations share one countdown and exactly one failure");
    keel_rt_audit_oom_disarm();
    check(keel_rt_audit_oom_hits() == 1, "disarm preserves the recorded hit");
    for (auto handle : handles) keel_bytes_destroy(handle);
    baseline.check_live("concurrent allocations restore the baseline when released");
}

void test_audit_http_wire() {
    const AuditBaseline baseline;
    keel_rt_audit_oom_arm(0);
    check(!keel_http_wire_open(-1, 0, nullptr) && keel_rt_audit_oom_hits() == 1, "wire open can fail cleanly");
    baseline.check_live("failed wire open leaves no live storage");
    keel_rt_audit_oom_arm(0);
    check(keel_http_wire_try_open(-1, 0, nullptr) == KEEL_HTTP_OUT_OF_MEMORY &&
              keel_rt_audit_oom_hits() == 1, "checked open preserves the allocation error");
    baseline.check_live("failed checked wire open leaves no live storage");

    const std::string request = "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 24576\r\n\r\n" +
                                std::string(24576, 'k');
    const auto listener = keel_tcp_listen_loopback(0);
    check(listener >= 0, "listen for the wire allocation test");
    for (const int64_t fail_after : {0, 1, 0, -1}) {
        const auto client = keel_tcp_connect_loopback(keel_tcp_local_port(listener));
        check(client >= 0, "connect to the wire test listener");
        const auto server = keel_tcp_accept(listener);
        check(server >= 0, "accept the wire test connection");
        const auto wire = keel_http_wire_open(server, 0, nullptr);
        check(wire && keel_rt_audit_live_handles() == baseline.handles + 1 &&
                  keel_rt_audit_live_bytes() > baseline.bytes, "wire owns its header and host bytes");
        const AuditBaseline before_read;
        keel_http_wire_timeouts(wire, 1'000'000'000, 1'000'000'000);
        check(keel_tcp_send_bytes(client, request.data(), request.size()) == static_cast<int64_t>(request.size()),
              "send a request large enough to grow the read buffer");
        if (fail_after >= 0) keel_rt_audit_oom_arm(fail_after);
        const char* frame = keel_http_wire_recv(wire, request.size(), 0);
        if (fail_after >= 0) {
            check(!frame && keel_http_wire_error(wire) == KEEL_HTTP_OUT_OF_MEMORY && keel_rt_audit_oom_hits() == 1 &&
                      keel_rt_audit_alloc_total() == before_read.attempts + fail_after + 1,
                  "cold pool allocation and cold or warm read growth fail at the selected attempt");
        } else {
            check(frame && frame == request, "wire reads the full request after disarming");
            std::free(const_cast<char*>(frame));
        }
        before_read.check_live("frame completion or failure releases the entire read buffer");
        keel_rt_audit_oom_disarm();
        keel_http_wire_destroy(wire);
        keel_tcp_close(client);
        baseline.check_live("wire destroy returns both live counters exactly to baseline");
    }
    keel_tcp_close(listener);
}

void test_heap_bytes() {
    keel_bytes_destroy(0);
    keel_bytes_destroy(0);
    check(!keel_bytes_create(-1) && !keel_bytes_is_arena_backed(0), "reject invalid Bytes capacity");
    const auto buffer = keel_bytes_create(1);
    check(buffer && !keel_bytes_is_arena_backed(buffer) && keel_bytes_push(buffer, 0xff),
          "create and push to heap Bytes");
    check(keel_bytes_append_str(buffer, "keel") && keel_bytes_push(buffer, 0) && keel_bytes_append(buffer, buffer),
          "grow heap Bytes and append to itself");
    const auto prefix = keel_bytes_slice(buffer, 0, 5);
    const auto suffix = keel_bytes_slice(buffer, 6, 12);
    const auto empty = keel_bytes_slice(buffer, 12, 12);
    const auto text_bytes = keel_bytes_from_str("keel");
    check(prefix && suffix && empty && text_bytes && !keel_bytes_is_arena_backed(suffix),
          "heap slicing and string construction");
    check(keel_bytes_len(buffer) == 12 && keel_bytes_starts_with(buffer, prefix) &&
              keel_bytes_ends_with(buffer, suffix) && keel_bytes_starts_with(buffer, empty) &&
              keel_bytes_ends_with(buffer, empty) && !keel_bytes_starts_with(buffer, text_bytes) &&
              !keel_bytes_ends_with(buffer, text_bytes) && !keel_bytes_starts_with(prefix, buffer) &&
              !keel_bytes_ends_with(prefix, buffer),
          "prefix and suffix comparisons cover binary, empty, and oversized matches");
    check(keel_bytes_index_of_byte(buffer, 0xff, 1) == 6 && keel_bytes_index_of_byte(buffer, 0, 0) == 5 &&
              keel_bytes_index_of_byte(buffer, 0, 6) == 11 && keel_bytes_index_of_byte(buffer, 'z', 0) == -1 &&
              keel_bytes_index_of_byte(buffer, 0, -1) == -1 && keel_bytes_index_of_byte(buffer, 0, 12) == -1 &&
              keel_bytes_index_of_byte(buffer, 256, 0) == -1 && !keel_bytes_to_str(buffer),
          "byte search handles unsigned and NUL bytes, bounds, and missing matches");
    const char* borrowed = keel_bytes_borrow_cstr(buffer, 7);
    check(borrowed == keel_bytes_data(buffer) + 7 && std::strcmp(borrowed, "keel") == 0 &&
              !keel_bytes_borrow_cstr(prefix, 1) && !keel_bytes_borrow_cstr(buffer, -1) &&
              !keel_bytes_borrow_cstr(buffer, 12) && !keel_bytes_borrow_cstr(0, 0),
          "borrow only an in-bounds NUL-terminated suffix without copying");
    const char* text = keel_bytes_to_str(text_bytes);
    check(text && std::strcmp(text, "keel") == 0, "heap conversion produces an independent string");
    std::free(const_cast<char*>(text));

    check(keel_bytes_reserve(buffer, 128) && keel_bytes_capacity(buffer) >= 140 &&
              keel_bytes_len(buffer) == 12 && keel_bytes_at(buffer, 6) == 0xff,
          "reserve adds room beyond length and preserves contents");
    const auto capacity = keel_bytes_capacity(buffer);
    const auto data = keel_bytes_data(buffer);
    check(!keel_bytes_reserve(buffer, -1) && !keel_bytes_reserve(buffer, INT64_MAX) &&
              keel_bytes_capacity(buffer) == capacity && keel_bytes_data(buffer) == data,
          "invalid Bytes reserve leaves storage intact");
    keel_bytes_clear(buffer);
    check(keel_bytes_len(buffer) == 0 && keel_bytes_capacity(buffer) == capacity &&
              keel_bytes_data(buffer) == data && keel_bytes_push(buffer, 'x') && keel_bytes_at(buffer, 0) == 'x',
          "clear keeps reusable capacity");
    for (const auto handle : {buffer, prefix, suffix, empty, text_bytes}) keel_bytes_destroy(handle);
}

void test_bytes_zero_initialized_capacity() {
    const auto heap = keel_bytes_create(37);
    check(heap, "create heap Bytes for zero-initialized capacity");
    const auto heap_capacity = keel_bytes_capacity(heap);
    check(heap_capacity >= 37, "heap Bytes exposes requested capacity");
    keel_bytes_commit(heap, heap_capacity);
    for (int64_t i = 0; i < heap_capacity; ++i)
        check(keel_bytes_at(heap, i) == 0, "fresh heap Bytes capacity is zero-initialized");
    check(keel_bytes_reserve(heap, 53) && keel_bytes_capacity(heap) > heap_capacity,
          "grow heap Bytes capacity for zero-initialization check");
    const auto heap_grown = keel_bytes_capacity(heap);
    keel_bytes_commit(heap, heap_grown);
    for (int64_t i = 0; i < heap_grown; ++i)
        check(keel_bytes_at(heap, i) == 0, "grown heap Bytes capacity is zero-initialized");
    keel_bytes_destroy(heap);

    ScopedArena scope;
    const auto arena = keel_bytes_create(41);
    check(arena && keel_bytes_is_arena_backed(arena), "create arena Bytes for zero-initialized capacity");
    const auto arena_capacity = keel_bytes_capacity(arena);
    check(arena_capacity >= 41, "arena Bytes exposes requested capacity");
    keel_bytes_commit(arena, arena_capacity);
    for (int64_t i = 0; i < arena_capacity; ++i)
        check(keel_bytes_at(arena, i) == 0, "fresh arena Bytes capacity is zero-initialized");
    check(keel_bytes_reserve(arena, 79) && keel_bytes_capacity(arena) > arena_capacity,
          "grow arena Bytes capacity for zero-initialization check");
    const auto arena_grown = keel_bytes_capacity(arena);
    keel_bytes_commit(arena, arena_grown);
    for (int64_t i = 0; i < arena_grown; ++i)
        check(keel_bytes_at(arena, i) == 0, "grown arena Bytes capacity is zero-initialized");
}

void test_inline_bytes() {
    const AuditBaseline baseline;
    const auto buffer = keel_bytes_create_owned(1);
    check(buffer && keel_rt_audit_alloc_total() == baseline.attempts + 1 &&
              address(keel_bytes_inline_address(buffer)) == keel_bytes_data(buffer),
          "short Bytes allocate their header and payload together");
    const AuditBaseline before_growth;
    keel_bytes_data(buffer)[0] = 'x';
    keel_bytes_commit(buffer, 1);
    check(keel_bytes_reserve(buffer, 23) && keel_bytes_capacity(buffer) == 24 &&
              keel_rt_audit_alloc_total() == before_growth.attempts &&
              address(keel_bytes_inline_address(buffer)) == keel_bytes_data(buffer),
          "growth up to the inline limit keeps the allocation and address");
    keel_bytes_data(buffer)[23] = 'y';
    keel_rt_audit_oom_arm(0);
    check(!keel_bytes_reserve(buffer, 24) && keel_bytes_capacity(buffer) == 24 &&
              keel_bytes_len(buffer) == 1 && keel_rt_audit_oom_hits() == 1,
          "failed spill preserves the inline buffer");
    before_growth.check_live("failed spill owns no additional storage");
    keel_rt_audit_oom_disarm();
    check(keel_bytes_reserve(buffer, 24) &&
              address(keel_bytes_inline_address(buffer)) != keel_bytes_data(buffer),
          "growth past the inline limit spills to external storage");
    keel_bytes_commit(buffer, 25);
    check(keel_bytes_at(buffer, 0) == 'x' && keel_bytes_at(buffer, 23) == 'y' &&
              keel_bytes_at(buffer, 24) == 0,
          "spill preserves raw writes beyond the old length and zeros new storage");
    keel_bytes_destroy(buffer);
    baseline.check_live("destroy releases both the spilled payload and inline header");
}

void test_nested_bytes() {
    const auto heap = keel_bytes_from_str("heap");
    ScopedArena outer;
    const auto buffer = keel_bytes_from_str("outer");
    check(buffer && keel_bytes_is_arena_backed(buffer) && outer.owns(address(buffer)) &&
              outer.owns(keel_bytes_data(buffer)),
          "scoped Bytes header and initial data belong to the creation arena");
    {
        ScopedArena inner;
        const auto inner_before = keel_chunk_mgr_stats(inner.arena);
        check(keel_bytes_reserve(buffer, 8192) && keel_bytes_append(buffer, buffer) &&
                  keel_bytes_append(heap, heap) && outer.owns(keel_bytes_data(buffer)) &&
                  !keel_bytes_is_arena_backed(heap) &&
                  keel_chunk_mgr_stats(inner.arena).used_bytes == inner_before.used_bytes,
              "heap and arena Bytes retain their allocator during nested growth");
        const auto slice = keel_bytes_slice(buffer, 2, 7);
        check(slice && inner.owns(address(slice)) && inner.owns(keel_bytes_data(slice)),
              "slice uses the arena active at the time of the copy");
        const auto used = keel_chunk_mgr_stats(inner.arena).used_bytes;
        keel_bytes_destroy(slice);
        keel_bytes_destroy(slice);
        check(keel_bytes_len(slice) == 5 && keel_chunk_mgr_stats(inner.arena).used_bytes == used,
              "scoped Bytes destroy is a no-op");
        const char* text = keel_bytes_to_str(slice);
        check(inner.owns(text) && std::strcmp(text, "terou") == 0, "slice converts to scoped text");
    }
    const auto data = keel_bytes_data(buffer);
    check(!keel_bytes_reserve(buffer, 2 * KEEL_CHUNK_SIZE) && keel_bytes_data(buffer) == data &&
              keel_bytes_len(buffer) == 10 && std::memcmp(data, "outerouter", 10) == 0,
          "arena budget exhaustion preserves Bytes data");
    keel_bytes_destroy(heap);
}

void test_owned_bytes_in_scoped_arena() {
    const AuditBaseline baseline;
    std::array<int64_t, 3> survivors{};
    {
        ScopedArena scope;
        const auto source = keel_bytes_from_str("scoped");
        check(source && scope.owns(keel_bytes_data(source)), "source bytes belong to the scoped arena");
        const char* text = keel_bytes_to_str(source);
        check(text && scope.owns(text), "source text belongs to the scoped arena");
        const auto scoped_used = keel_chunk_mgr_stats(scope.arena).used_bytes;
        const std::array create = {
            +[](int64_t, const char*) { return keel_bytes_create_owned(1); },
            +[](int64_t input, const char*) { return keel_bytes_slice_owned(input, 1, 4); },
            +[](int64_t, const char* input) { return keel_bytes_from_str_owned(input); },
        };

        for (const auto make : create) {
            const AuditBaseline before;
            keel_rt_audit_oom_arm(0);
            check(!make(source, text) && keel_rt_audit_oom_hits() == 1 &&
                      keel_rt_audit_alloc_total() == before.attempts + 1,
                  "owned inline Bytes allocation reports OOM inside an arena");
            keel_rt_audit_oom_disarm();
            before.check_live("owned Bytes OOM leaves no audited storage");
            const auto handle = make(source, text);
            check(handle && !keel_bytes_is_arena_backed(handle) && !scope.owns(address(handle)) &&
                      !scope.owns(keel_bytes_data(handle)) &&
                      keel_rt_audit_live_handles() == baseline.handles + 1 && keel_rt_audit_live_bytes() > baseline.bytes,
                  "owned Bytes header and data use audited heap storage inside an arena");
            keel_bytes_destroy(handle);
            baseline.check_live("destroy releases owned Bytes while the arena is active");
        }

        for (size_t i = 0; i < survivors.size(); ++i) survivors[i] = create[i](source, text);
        check(survivors[0] && survivors[1] && survivors[2], "allocate buffers to retain across arena teardown");
        check(keel_bytes_append_str(survivors[0], "grown") && !keel_bytes_is_arena_backed(survivors[0]) &&
                  !scope.owns(keel_bytes_data(survivors[0])), "owned Bytes grow on the heap inside an arena");
        check(keel_bytes_set(source, 1, 'X'), "mutate the arena source after taking owned copies");
        const auto empty = keel_bytes_slice_owned(source, 6, 6);
        check(empty && !keel_bytes_is_arena_backed(empty) && keel_bytes_len(empty) == 0 &&
                  !keel_bytes_slice_owned(source, 3, 7), "owned slice handles empty and out-of-bounds ranges");
        keel_bytes_destroy(empty);
        check(keel_chunk_mgr_stats(scope.arena).used_bytes == scoped_used,
              "owned Bytes operations leave arena storage untouched");
    }
    const std::array expected = {"grown", "cop", "scoped"};
    for (size_t i = 0; i < survivors.size(); ++i) {
        const auto length = std::strlen(expected[i]);
        check(keel_bytes_len(survivors[i]) == static_cast<int64_t>(length) &&
                  std::memcmp(keel_bytes_data(survivors[i]), expected[i], length) == 0,
              "owned Bytes remain valid after arena destruction");
        keel_bytes_destroy(survivors[i]);
    }
    baseline.check_live("owned Bytes surviving arena teardown are released by destroy");
}

struct Element {
    int64_t size;
    int64_t align;
};

constexpr std::array<Element, 4> elements{{{1, 1}, {8, 8}, {24, 8}, {64, 64}}};

unsigned char* aligned_data(int64_t handle, Element elem) {
    const auto base = keel_typed_buf_data(handle);
    check(base && static_cast<uintptr_t>(base) % elem.align == 0, "typed storage is aligned");
    return static_cast<unsigned char*>(address(base));
}

int64_t exercise_typed_buffer(Element elem, bool scoped) {
    const auto buffer = keel_typed_buf_create(elem.size, elem.align, 0);
    check(buffer && keel_typed_buf_is_arena_backed(buffer) == scoped && !keel_typed_buf_data(buffer) &&
              !keel_typed_buf_len(buffer) && !keel_typed_buf_cap(buffer) && keel_typed_buf_reserve(buffer, 0),
          "typed buffer starts empty and captures its allocator");
    check(keel_typed_buf_reserve(buffer, 3) && keel_typed_buf_len(buffer) == 0, "reserve exposes uninitialized slots");
    auto* base = aligned_data(buffer, elem);
    for (int i = 0; i < 3; ++i) std::memset(base + i * elem.size, i + 1, static_cast<size_t>(elem.size));
    keel_typed_buf_set_len(buffer, 3);
    const auto before = keel_typed_buf_cap(buffer);
    check(keel_typed_buf_reserve(buffer, before) && keel_typed_buf_data(buffer) == (intptr_t)base,
          "reserve without growth retains the data pointer");
    check(keel_typed_buf_reserve(buffer, before + 1) && keel_typed_buf_cap(buffer) == 2 * before,
          "reserve doubles capacity when adding one slot");
    base = aligned_data(buffer, elem);
    for (int64_t i = 0; i < elem.size * 3; ++i) {
        check(base[i] == i / elem.size + 1, "growth preserves all initialized elements");
    }
    const auto capacity = keel_typed_buf_cap(buffer);
    keel_typed_buf_set_len(buffer, -1);
    keel_typed_buf_set_len(buffer, capacity + 1);
    check(keel_typed_buf_len(buffer) == 3 && !keel_typed_buf_reserve(buffer, -1), "reject invalid typed lengths");
    if (elem.size > 1 || scoped) {
        check(!keel_typed_buf_reserve(buffer, INT64_MAX) && keel_typed_buf_cap(buffer) == capacity &&
                  keel_typed_buf_data(buffer) == (intptr_t)base && keel_typed_buf_len(buffer) == 3 && base[0] == 1,
              "oversized typed reserve leaves original storage intact");
    }
    keel_typed_buf_clear(buffer);
    check(!keel_typed_buf_len(buffer) && keel_typed_buf_cap(buffer) == capacity &&
              keel_typed_buf_data(buffer) == (intptr_t)base,
          "typed clear retains its allocation");
    return buffer;
}

void test_heap_typed_buffers() {
    keel_typed_buf_set_len(0, 1);
    keel_typed_buf_clear(0);
    keel_typed_buf_destroy(0);
    check(!keel_typed_buf_data(0) && !keel_typed_buf_len(0) && !keel_typed_buf_cap(0) &&
              !keel_typed_buf_is_arena_backed(0) && !keel_typed_buf_reserve(0, 1),
          "zero typed handle is safe");
    check(!keel_typed_buf_create(0, 1, 1) && !keel_typed_buf_create(8, 0, 1) &&
              !keel_typed_buf_create(24, 3, 1) && !keel_typed_buf_create(24, 16, 1) &&
              !keel_typed_buf_create(1, 1, -1) && !keel_typed_buf_create(64, 64, INT64_MAX),
          "typed creation rejects invalid layout, capacity, and overflow");
    for (auto elem : elements) keel_typed_buf_destroy(exercise_typed_buffer(elem, false));
    keel_typed_buf_destroy(exercise_typed_buffer({128, 128}, false));
}

void test_nested_typed_buffer() {
    ScopedArena outer;
    const auto buffer = keel_typed_buf_create(128, 128, 1);
    check(buffer && outer.owns(address(buffer)) && keel_typed_buf_cap(buffer) == 1,
          "typed header and initial capacity use the scoped arena");
    auto* base = aligned_data(buffer, {128, 128});
    check(outer.owns(base), "aligned initial typed storage is arena-owned");
    std::memset(base, 0x5a, 128);
    keel_typed_buf_set_len(buffer, 1);
    {
        ScopedArena inner;
        const auto used = keel_chunk_mgr_stats(inner.arena).used_bytes;
        check(keel_typed_buf_reserve(buffer, 16), "grow outer typed buffer inside nested scope");
        base = aligned_data(buffer, {128, 128});
        check(outer.owns(base) && base[127] == 0x5a && keel_chunk_mgr_stats(inner.arena).used_bytes == used,
              "typed reserve uses the captured arena and preserves initialized contents");
    }
    check(!keel_typed_buf_reserve(buffer, KEEL_CHUNK_SIZE) && aligned_data(buffer, {128, 128}) == base &&
              keel_typed_buf_cap(buffer) >= 16 && keel_typed_buf_len(buffer) == 1 && base[0] == 0x5a,
          "arena budget exhaustion preserves typed storage");
    const auto used = keel_chunk_mgr_stats(outer.arena).used_bytes;
    keel_typed_buf_destroy(buffer);
    keel_typed_buf_destroy(buffer);
    check(keel_typed_buf_len(buffer) == 1 && keel_chunk_mgr_stats(outer.arena).used_bytes == used,
          "scoped typed destroy is a no-op");
}

#if defined(__APPLE__)
mach_vm_size_t resident_bytes() {
    mach_task_basic_info_data_t info{};
    mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
    check(task_info(mach_task_self(), MACH_TASK_BASIC_INFO, reinterpret_cast<task_info_t>(&info),
                    &count) == KERN_SUCCESS,
          "read resident memory");
    return info.resident_size;
}
#endif

template<typename Request>
void check_requests(Request request) {
    constexpr int warmup = 1'000;
    constexpr int requests = 100'000;
    const auto baseline = keel_global_chunk_pool_stats().checked_out;
    for (int i = 0; i < warmup; ++i) request(i);
    const auto warmed = keel_global_chunk_pool_stats();
    check(warmed.checked_out == baseline, "warmup returns all arena chunks");
#if defined(__APPLE__)
    const auto warmed_rss = resident_bytes();
#endif
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    start_counting_heap_calls();
#endif
    for (int i = 0; i < requests; ++i) {
        request(i);
        const auto pool = keel_global_chunk_pool_stats();
        check(pool.checked_out == baseline && pool.total_allocated == warmed.total_allocated,
              "each warm request returns all chunks and reuses existing allocations");
    }
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    count_heap_calls.store(false, std::memory_order_relaxed);
    check(allocations == 0 && frees == 0, "warm scoped requests make zero heap allocation or free calls");
#endif
#if defined(__APPLE__)
    check(resident_bytes() <= warmed_rss + 4 * 1024 * 1024, "warm scoped requests keep flat RSS");
#endif
    check(!keel_mem_has_scoped_arena(), "request teardown restores the ambient allocator");
}

void test_scoped_requests() {
    std::array<char, 4097> payload;
    payload.fill('k');
    payload.back() = '\0';
    check_requests([&](int) {
        ScopedArena scope;
        const auto buffer = keel_bytes_create(4096);
        check(buffer && scope.owns(address(buffer)) && scope.owns(keel_bytes_data(buffer)) &&
                  keel_bytes_append_str(buffer, payload.data()) && keel_bytes_push(buffer, '!') &&
                  keel_bytes_capacity(buffer) > 4096 && scope.owns(keel_bytes_data(buffer)),
              "scoped requests grow through a 4 KiB boundary");
        const auto copy = keel_bytes_slice(buffer, 0, 4097);
        check(copy && scope.owns(address(copy)) && scope.owns(keel_bytes_data(copy)), "request slice is arena-owned");
        const char* text = keel_bytes_to_str(copy);
        check(scope.owns(text) && text[4096] == '!' && text[4097] == '\0' &&
                  std::memcmp(text, payload.data(), 4096) == 0,
              "request string preserves the prefix and appended byte");
    });
    check_requests([](int i) {
        ScopedArena scope;
        const auto buffer = exercise_typed_buffer(elements[static_cast<size_t>(i) % elements.size()], true);
        check(scope.owns(address(buffer)) && scope.owns(address(keel_typed_buf_data(buffer))),
              "scoped typed request storage belongs to its arena");
    });
}

}  // namespace

int main() {
    check(!keel_mem_has_scoped_arena(), "tests start without a scoped arena");
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    check(__sanitizer_install_malloc_and_free_hooks(on_allocation, on_free) > 0, "install sanitizer heap hooks");
    start_counting_heap_calls();
#endif
    test_heap_bytes();
    test_bytes_zero_initialized_capacity();
    test_inline_bytes();
    test_heap_typed_buffers();
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    count_heap_calls.store(false, std::memory_order_relaxed);
    check(allocations > 0 && allocations == frees, "heap buffer allocations are visible and balanced");
#endif
    test_nested_typed_buffer();
    test_nested_bytes();
    test_owned_bytes_in_scoped_arena();
    test_scoped_requests();
    test_audit_live_heap();
    test_audit_oom();
    test_audit_concurrent_oom();
    test_audit_http_wire();
    std::puts("runtime collections passed (100,000 Bytes and 100,000 typed-buffer requests)");
}
