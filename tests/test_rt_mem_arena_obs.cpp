#include "../src/runtime/rt_mem_internal.h"
#include "keel/runtime/rt_core.h"

#include <array>
#include <atomic>
#include <barrier>
#include <cstdio>
#include <cstdlib>
#include <thread>

#if defined(_MSC_VER)
#define TEST_NOINLINE __declspec(noinline)
#else
#define TEST_NOINLINE __attribute__((noinline))
#endif

using Stack = std::array<uint64_t, KEEL_MEM_PC_DEPTH>;

static_assert(sizeof(keel_chunk_birth_t) == 16);
static_assert(KEEL_MEM_GC_ROOT_DEPTH == 8);

static void check(bool condition, const char* message) {
    if (condition) return;
    std::fprintf(stderr, "FAIL: %s\n", message);
    std::abort();
}

static void check_stack(uint32_t id, const Stack& expected) {
    Stack pcs{};
    check(keel_mem_pc_lookup(id, pcs.data()) && pcs == expected, "resolve all published PCs");
}

static constexpr size_t chunk_start = 64;

static size_t offset_in_chunk(void* ptr) {
    return reinterpret_cast<uintptr_t>(ptr) - reinterpret_cast<uintptr_t>(keel_chunk_from_ptr(ptr));
}

static void test_growth_and_lifetime() {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    auto* parent = keel_island_create(8 * KEEL_CHUNK_SIZE);
    auto* child = keel_island_create(4 * KEEL_CHUNK_SIZE);
    check(parent && child, "create adoptable arenas");

    auto first = keel_chunk_mgr_alloc(child->chunk_mgr, 60 * 1024);
    auto growth = keel_chunk_mgr_alloc(child->chunk_mgr, 60 * 1024);
    keel_chunk_birth_t birth{};
    check(first.ptr && !keel_mem_chunk_birth(first, &birth), "manager creation has no growth record");
    check(keel_mem_chunk_birth(growth, &birth) && birth.origin_mgr_id == child->mgr_id,
          "normal growth records its manager of origin");
    check(birth.start_offset <= KEEL_MEM_MAX_START_OFFSET &&
              offset_in_chunk(growth.ptr) == chunk_start + birth.start_offset &&
              offset_in_chunk(growth.ptr) % 64 == 0, "growth offset preserves object alignment");
    Stack pcs{};
    check(keel_mem_pc_lookup(birth.pc_stack_id, pcs.data()) && pcs[0], "growth captures caller PCs");
    const auto original_birth = birth;

    auto oversized = keel_chunk_mgr_alloc(child->chunk_mgr, KEEL_CHUNK_SIZE - chunk_start);
    check(keel_mem_chunk_birth(oversized, &birth) && birth.start_offset == 0 &&
              offset_in_chunk(oversized.ptr) == chunk_start, "oversized exact fit stays in one page");

    keel_island_set_root(child, growth.ptr);
    check(keel_island_adopt(parent, child) == growth.ptr, "adopt the recorded chunk");
    check(keel_island_freeze(parent) == parent, "freeze the adopting island");
    check(keel_mem_chunk_birth(growth, &birth) && birth.origin_mgr_id == original_birth.origin_mgr_id &&
              birth.pc_stack_id == original_birth.pc_stack_id && birth.start_offset == original_birth.start_offset,
          "adopt and freeze preserve the original birth");
    check(!keel_chunk_mgr_alloc(parent->chunk_mgr, 1).ptr, "frozen arena stays read-only");
    keel_island_release_frozen(parent);
    check(!keel_mem_chunk_birth(growth, &birth), "retired chunk has no live birth");

    keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
    auto* replacement = keel_chunk_mgr_create(3 * KEEL_CHUNK_SIZE);
    check(replacement, "create a replacement manager");
    check(keel_chunk_mgr_alloc(replacement, 60 * 1024).ptr, "fill replacement manager");
    auto unobserved = keel_chunk_mgr_alloc(replacement, 60 * 1024);
    check(unobserved.ptr && offset_in_chunk(unobserved.ptr) == chunk_start &&
              !keel_mem_chunk_birth(unobserved, &birth), "unobserved growth clears any previous birth");
    keel_chunk_mgr_dispose(replacement);
}

static void check_allocation_start(keel_island_t* island, keel_managed_ref_t first) {
    auto* base = reinterpret_cast<unsigned char*>(keel_chunk_from_ptr(first.ptr));
    auto* start = static_cast<unsigned char*>(first.ptr);
    check(start > base + chunk_start && keel_chunk_validate(first), "validate the first allocation");
    keel_island_set_root(island, first.ptr);
    for (void* prefix : {base + chunk_start, start - 1}) {
        check(!keel_chunk_validate({prefix, first.generation}), "reject a ref into the unallocated prefix");
        struct RootAttempt {
            keel_island_t* island;
            void* root;
        } attempt{island, prefix};
        auto set_root = [](void* ctx) -> int64_t {
            auto& args = *static_cast<RootAttempt*>(ctx);
            keel_island_set_root(args.island, args.root);
            return 0;
        };
        check(!keel_rt_isolate_call(set_root, &attempt, nullptr, nullptr, nullptr, nullptr) &&
                  keel_island_get_root(island) == first.ptr, "reject a prefix root and retain the valid root");
    }
}

static void test_allocation_start() {
    bool checked_spill = false;
    bool checked_oversized = false;
    for (int repeat = 0; repeat < 32 && !(checked_spill && checked_oversized); ++repeat) {
        keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
        auto* island = keel_island_create(6 * KEEL_CHUNK_SIZE);
        check(island, "create an island to check its allocation bounds");
        auto* mgr = island->chunk_mgr;
        check(keel_chunk_mgr_alloc(mgr, 60 * 1024).ptr, "fill the initial chunk");
        auto growth = keel_chunk_mgr_alloc(mgr, 60 * 1024);
        auto oversized = keel_chunk_mgr_alloc(mgr, KEEL_CHUNK_SIZE);
        check(growth.ptr && oversized.ptr, "allocate normal growth and oversized chunks");
        if (offset_in_chunk(oversized.ptr) > chunk_start) {
            check_allocation_start(island, oversized);
            checked_oversized = true;
        }
        if (offset_in_chunk(growth.ptr) > chunk_start) {
            check_allocation_start(island, growth);
            check(keel_chunk_mgr_alloc_bytes(mgr, 16), "advance the logical cursor to a 16-byte phase");
            keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
            keel_managed_ref_t spill{keel_chunk_mgr_alloc_bytes(mgr, 4016), growth.generation};
            check(spill.ptr && keel_chunk_from_ptr(spill.ptr) != keel_chunk_from_ptr(growth.ptr) &&
                      offset_in_chunk(spill.ptr) == chunk_start + 16, "spill preserves phase with observation off");
            check_allocation_start(island, spill);
            checked_spill = true;
        }
        auto* root = keel_island_get_root(island);
        check(keel_island_freeze(island) == island && keel_island_get_root(island) == root,
              "freeze preserves the accepted root");
        keel_island_release_frozen(island);
    }
    check(checked_spill && checked_oversized, "exercise a jittered normal chunk, oversized chunk and an aligned spill");
}

static void test_budget() {
    constexpr size_t budget_chunks = 16;
    constexpr int64_t budget_bytes = budget_chunks * KEEL_CHUNK_SIZE;
    for (auto mode : {KEEL_MEM_CENSUS, KEEL_MEM_SAFE_RECLAIM}) {
        keel_mem_set_obs_mode(mode);
        bool saw_jittered_spill = false;
        for (int repeat = 0; repeat < 32; ++repeat) {
            auto* mgr = keel_chunk_mgr_create(budget_bytes);
            check(mgr, "create a manager with an exact chunk budget");
            for (size_t i = 0; i < budget_chunks; ++i) {
                auto large = keel_chunk_mgr_alloc(mgr, 60 * 1024);
                auto small = keel_chunk_mgr_alloc(mgr, 4032);
                check(large.ptr && small.ptr, "jitter cannot charge an extra logical header");
                if (keel_chunk_from_ptr(small.ptr) != keel_chunk_from_ptr(large.ptr)) {
                    keel_chunk_birth_t birth{};
                    check(keel_mem_chunk_birth(small, &birth) && birth.origin_mgr_id == mgr->mgr_id &&
                              birth.pc_stack_id && offset_in_chunk(small.ptr) == chunk_start + birth.start_offset,
                          "a physical spill records its own birth and offset");
                    saw_jittered_spill |= birth.start_offset > 0;
                }
            }
            check(keel_chunk_mgr_stats(mgr).used_bytes == budget_bytes &&
                      !keel_chunk_mgr_alloc(mgr, 64).ptr, "jitter respects exact exhaustion");
            keel_chunk_mgr_dispose(mgr);
        }
        check(saw_jittered_spill, "exercise a fresh offset on a physical spill");
    }

    auto exercise = [](keel_mem_obs_mode_t mode, int64_t budget) {
        keel_mem_set_obs_mode(mode);
        auto* mgr = keel_chunk_mgr_create(budget);
        check(mgr, "create a manager for mixed alignment accounting");
        for (unsigned i = 0; i < 2048; ++i) {
            size_t bytes = 17 + (i * 193 % 2001);
            void* ptr = i % 3 ? keel_chunk_mgr_alloc_bytes(mgr, bytes) : keel_chunk_mgr_alloc(mgr, bytes).ptr;
            check(ptr && offset_in_chunk(ptr) % (i % 3 ? 16 : 64) == 0,
                  "logical boundaries preserve mixed alignments and budget");
            static_cast<unsigned char*>(ptr)[bytes - 1] = 0x5a;
        }
        auto used = keel_chunk_mgr_stats(mgr).used_bytes;
        keel_chunk_mgr_dispose(mgr);
        return used;
    };
    auto expected = exercise(KEEL_MEM_OBS_OFF, 64 * KEEL_CHUNK_SIZE);
    check(exercise(KEEL_MEM_CENSUS, expected) == expected, "observation preserves logical byte accounting");
}

static TEST_NOINLINE keel_managed_ref_t allocate_growth_site(keel_chunk_mgr_t* mgr) {
    auto ref = keel_chunk_mgr_alloc(mgr, 64);
    std::atomic_signal_fence(std::memory_order_seq_cst);
    return ref;
}

static volatile unsigned caller_marker;

static TEST_NOINLINE keel_managed_ref_t primary_site(keel_chunk_mgr_t* mgr) {
    auto ref = allocate_growth_site(mgr);
    caller_marker = 1;
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t fixed_stride_site(keel_chunk_mgr_t* mgr) {
    auto ref = allocate_growth_site(mgr);
    caller_marker = 2;
    return ref;
}

static void test_mixed_attribution(keel_chunk_mgr_t* mgr, keel_mem_obs_mode_t mode) {
    constexpr size_t stride = (KEEL_CHUNK_SIZE - chunk_start) / 64;
    constexpr unsigned expected_chunks = 192;
    std::array<unsigned, KEEL_MEM_PC_SLOTS + 1> counts{};
    std::array<bool, KEEL_MEM_PC_SLOTS + 1> primary{};
    std::array<bool, KEEL_MEM_MAX_START_OFFSET / 64 + 1> offsets{};
    unsigned growths = 0;
    auto* chunk = mgr->chunk;
    keel_mem_set_obs_mode(mode);
    for (size_t i = 0; i < expected_chunks * stride; ++i) {
        size_t slot = i % stride;
        bool noise = slot == 0 || slot >= stride - KEEL_MEM_MAX_START_OFFSET / 64;
        auto ref = noise ? fixed_stride_site(mgr) : primary_site(mgr);
        check(ref.ptr, "allocate the mixed workload within its original budget");
        auto* current = keel_chunk_from_ptr(ref.ptr);
        if (current == chunk) continue;
        chunk = current;
        ++growths;
        if (mode == KEEL_MEM_OBS_OFF) {
            check(noise, "without jitter every chunk boundary hits the fixed-stride site");
            continue;
        }

        keel_chunk_birth_t birth{};
        check(keel_mem_chunk_birth(ref, &birth) && birth.pc_stack_id > 0 &&
                  birth.pc_stack_id <= KEEL_MEM_PC_SLOTS, "attribute every new chunk");
        check(birth.start_offset <= KEEL_MEM_MAX_START_OFFSET && birth.start_offset % 64 == 0,
              "random start offset stays within the aligned range");
        offsets[birth.start_offset / 64] = true;
        const auto id = birth.pc_stack_id;
        check(counts[id] == 0 || primary[id] == !noise, "the PC stack distinguishes both callers");
        primary[id] = !noise;
        ++counts[id];
    }
    check(growths >= expected_chunks - 1, "exercise enough true physical growths");
    if (mode != KEEL_MEM_OBS_OFF) {
        size_t top = 0;
        unsigned distinct_offsets = 0;
        for (size_t i = 1; i < counts.size(); ++i) {
            if (counts[i] > counts[top]) top = i;
        }
        for (bool seen : offsets) distinct_offsets += seen;
        check(top && primary[top] && counts[top] > growths / 2,
              "the primary caller wins Top-1 against noise at both ends of the stride");
        check(distinct_offsets > 1, "growth uses varying offsets");
    }
}

static void test_depot_concurrency_and_overflow() {
    constexpr unsigned threads = 8;
    constexpr unsigned keys = 64;
    std::array<std::array<uint32_t, keys>, threads> results{};
    std::barrier start(threads);
    std::array<std::thread, threads> workers;
    auto stack_for = [](unsigned key) -> Stack { return {0x10000, 0x20000, 0x30000, 0x40000 + key}; };
    for (unsigned t = 0; t < threads; ++t) {
        workers[t] = std::thread([&, t] {
            start.arrive_and_wait();
            for (unsigned i = 0; i < keys; ++i) {
                unsigned key = (i + t) % keys;
                auto pcs = stack_for(key);
                auto id = keel_mem_pc_intern(pcs.data());
                check_stack(id, pcs);
                results[t][key] = id;
            }
        });
    }
    for (auto& worker : workers) worker.join();
    for (const auto& row : results) check(row == results[0], "concurrent equal stacks share one ID");

    const Stack short_stack{0x1234, 0, 0, 0};
    check_stack(keel_mem_pc_intern(short_stack.data()), short_stack);

    std::array<bool, KEEL_MEM_PC_SLOTS + 1> occupied{};
    Stack pcs{};
    unsigned free_slots = 0;
    for (uint32_t id = 1; id <= KEEL_MEM_PC_SLOTS; ++id) {
        occupied[id] = keel_mem_pc_lookup(id, pcs.data());
        free_slots += !occupied[id];
    }
    auto fill = [](unsigned key) -> Stack { return {1, 2, 3, 1 + key}; };
    for (unsigned i = 0; i < free_slots - 2; ++i) {
        auto stack = fill(i);
        auto id = keel_mem_pc_intern(stack.data());
        check(id > 0 && id <= KEEL_MEM_PC_SLOTS && !occupied[id], "all 2048 slots accept distinct stacks");
        occupied[id] = true;
    }
    std::array<uint32_t, threads> last_ids{};
    for (unsigned t = 0; t < threads; ++t) {
        workers[t] = std::thread([&, t] {
            auto stack = fill(free_slots - 2 + t % 2);
            start.arrive_and_wait();
            last_ids[t] = keel_mem_pc_intern(stack.data());
            check_stack(last_ids[t], stack);
        });
    }
    for (auto& worker : workers) worker.join();
    check(last_ids[0] != last_ids[1], "the final two slots accept two distinct stacks under contention");
    for (unsigned t = 2; t < threads; ++t) {
        check(last_ids[t] == last_ids[t % 2], "last-slot contention preserves established IDs");
    }
    auto missing = fill(free_slots);
    check(keel_mem_pc_intern(missing.data()) == KEEL_MEM_PC_OVERFLOW &&
              keel_mem_pc_intern(missing.data()) == KEEL_MEM_PC_OVERFLOW &&
              !keel_mem_pc_lookup(KEEL_MEM_PC_OVERFLOW, pcs.data()), "overflow uses one stable unresolved ID");
    for (unsigned i = 0; i < keys; ++i) {
        auto stack = stack_for(i);
        check(keel_mem_pc_intern(stack.data()) == results[0][i], "a full table preserves every existing ID");
    }

    auto* mgr = keel_chunk_mgr_create(3 * KEEL_CHUNK_SIZE);
    check(mgr && keel_chunk_mgr_alloc(mgr, 60 * 1024).ptr, "fill a chunk with a full PC depot");
    auto ref = keel_chunk_mgr_alloc(mgr, 60 * 1024);
    keel_chunk_birth_t birth{};
    check(keel_mem_chunk_birth(ref, &birth) && birth.pc_stack_id == KEEL_MEM_PC_OVERFLOW,
          "growth keeps its certificate when its stack falls in the overflow bucket");
    keel_chunk_mgr_dispose(mgr);
}

int main() {
    test_growth_and_lifetime();
    test_allocation_start();
    test_budget();

    constexpr auto budget = 192 * KEEL_CHUNK_SIZE;
    auto* baseline = keel_chunk_mgr_create(budget);
    check(baseline, "create a baseline arena");
    test_mixed_attribution(baseline, KEEL_MEM_OBS_OFF);
    keel_chunk_mgr_dispose(baseline);

    auto* arena = keel_chunk_mgr_create(budget);
    check(arena, "create an observed arena");
    test_mixed_attribution(arena, KEEL_MEM_CENSUS);
    keel_chunk_mgr_dispose(arena);

    auto* island = keel_island_create(budget);
    check(island, "create an observed freezeable arena");
    test_mixed_attribution(island->chunk_mgr, KEEL_MEM_SAFE_RECLAIM);
    keel_island_release_frozen(keel_island_freeze(island));

    test_depot_concurrency_and_overflow();
    keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
    keel_chunk_pool_reclaim_idle();
}
