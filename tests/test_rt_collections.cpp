#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_mem.h"

#include <array>
#include <cstdio>
#include <cstdlib>
#include <cstring>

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
    test_heap_typed_buffers();
#if defined(KEEL_TEST_ASAN_HEAP_HOOKS)
    count_heap_calls.store(false, std::memory_order_relaxed);
    check(allocations > 0 && allocations == frees, "heap buffer allocations are visible and balanced");
#endif
    test_nested_typed_buffer();
    test_nested_bytes();
    test_scoped_requests();
    std::puts("runtime collections passed (100,000 Bytes and 100,000 typed-buffer requests)");
}
