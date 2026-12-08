/* The runtime ABI headers use C11 declarations. Keep their layouts intact
 * while checking this test's code in C99 mode. */
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "../../runtime/native/rt_mem_internal.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_internal.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER)
#include <intrin.h>
#define TEST_NOINLINE __declspec(noinline)
#else
#define TEST_NOINLINE __attribute__((noinline))
#endif

typedef struct {
    uint64_t frames[KEEL_MEM_PC_DEPTH];
} Stack;

typedef char check_chunk_birth_size[sizeof(keel_chunk_birth_t) == 16 ? 1 : -1];
typedef char check_gc_root_depth[KEEL_MEM_GC_ROOT_DEPTH == 8 ? 1 : -1];

/* Checks and their side effects stay active in release builds. */
static void check(bool condition, const char* message) {
    if (condition) return;
    fprintf(stderr, "FAIL: %s\n", message);
    abort();
}

static void check_stack(uint32_t id, const Stack* expected) {
    Stack pcs = {0};
    check(keel_mem_pc_lookup(id, pcs.frames) &&
              memcmp(pcs.frames, expected->frames, sizeof(pcs.frames)) == 0,
          "resolve all published PCs");
}

static const size_t chunk_start = 64;

static size_t offset_in_chunk(void* ptr) {
    return (uintptr_t)ptr - (uintptr_t)keel_chunk_from_ptr(ptr);
}

static void test_growth_and_lifetime(void) {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    keel_island_t* parent = keel_island_create(8 * KEEL_CHUNK_SIZE);
    keel_island_t* child = keel_island_create(4 * KEEL_CHUNK_SIZE);
    check(parent && child, "create adoptable arenas");

    keel_managed_ref_t first = keel_chunk_mgr_alloc(child->chunk_mgr, 60 * 1024);
    keel_managed_ref_t growth = keel_chunk_mgr_alloc(child->chunk_mgr, 60 * 1024);
    keel_chunk_birth_t birth = {0};
    check(first.ptr && !keel_mem_chunk_birth(first, &birth), "manager creation has no growth record");
    check(keel_mem_chunk_birth(growth, &birth) && birth.origin_mgr_id == child->mgr_id,
          "normal growth records its manager of origin");
    check(birth.start_offset <= KEEL_MEM_MAX_START_OFFSET &&
              offset_in_chunk(growth.ptr) == chunk_start + birth.start_offset &&
              offset_in_chunk(growth.ptr) % 64 == 0, "growth offset preserves object alignment");
    Stack pcs = {0};
    check(keel_mem_pc_lookup(birth.pc_stack_id, pcs.frames) && pcs.frames[0], "growth captures caller PCs");
    const keel_chunk_birth_t original_birth = birth;

    keel_managed_ref_t oversized = keel_chunk_mgr_alloc(child->chunk_mgr, KEEL_CHUNK_SIZE - chunk_start);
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
    keel_chunk_mgr_t* replacement = keel_chunk_mgr_create(3 * KEEL_CHUNK_SIZE);
    check(replacement != NULL, "create a replacement manager");
    check(keel_chunk_mgr_alloc(replacement, 60 * 1024).ptr != NULL, "fill replacement manager");
    keel_managed_ref_t unobserved = keel_chunk_mgr_alloc(replacement, 60 * 1024);
    check(unobserved.ptr && offset_in_chunk(unobserved.ptr) == chunk_start &&
              !keel_mem_chunk_birth(unobserved, &birth), "unobserved growth clears any previous birth");
    keel_chunk_mgr_dispose(replacement);
}

typedef struct {
    keel_island_t* island;
    void* root;
} RootAttempt;

static int64_t set_root(void* ctx) {
    RootAttempt* args = ctx;
    keel_island_set_root(args->island, args->root);
    return 0;
}

static void check_allocation_start(keel_island_t* island, keel_managed_ref_t first) {
    unsigned char* base = (unsigned char*)keel_chunk_from_ptr(first.ptr);
    unsigned char* start = first.ptr;
    check(start > base + chunk_start && keel_chunk_validate(first), "validate the first allocation");
    keel_island_set_root(island, first.ptr);
    void* prefixes[] = {base + chunk_start, start - 1};
    for (size_t i = 0; i < sizeof(prefixes) / sizeof(prefixes[0]); ++i) {
        void* prefix = prefixes[i];
        check(!keel_chunk_validate((keel_managed_ref_t){prefix, first.generation}),
              "reject a ref into the unallocated prefix");
        RootAttempt attempt = {island, prefix};
        check(!keel_rt_isolate_call(set_root, &attempt, NULL, NULL, NULL, NULL) &&
                  keel_island_get_root(island) == first.ptr, "reject a prefix root and retain the valid root");
    }
}

static void test_allocation_start(void) {
    bool checked_spill = false;
    bool checked_oversized = false;
    for (int repeat = 0; repeat < 32 && !(checked_spill && checked_oversized); ++repeat) {
        keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
        keel_island_t* island = keel_island_create(6 * KEEL_CHUNK_SIZE);
        check(island != NULL, "create an island to check its allocation bounds");
        keel_chunk_mgr_t* mgr = island->chunk_mgr;
        check(keel_chunk_mgr_alloc(mgr, 60 * 1024).ptr != NULL, "fill the initial chunk");
        keel_managed_ref_t growth = keel_chunk_mgr_alloc(mgr, 60 * 1024);
        keel_managed_ref_t oversized = keel_chunk_mgr_alloc(mgr, KEEL_CHUNK_SIZE);
        check(growth.ptr && oversized.ptr, "allocate normal growth and oversized chunks");
        if (offset_in_chunk(oversized.ptr) > chunk_start) {
            check_allocation_start(island, oversized);
            checked_oversized = true;
        }
        if (offset_in_chunk(growth.ptr) > chunk_start) {
            check_allocation_start(island, growth);
            check(keel_chunk_mgr_alloc_bytes(mgr, 16) != NULL, "advance the logical cursor to a 16-byte phase");
            keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
            keel_managed_ref_t spill = {keel_chunk_mgr_alloc_bytes(mgr, 4016), growth.generation};
            check(spill.ptr && keel_chunk_from_ptr(spill.ptr) != keel_chunk_from_ptr(growth.ptr) &&
                      offset_in_chunk(spill.ptr) == chunk_start + 16, "spill preserves phase with observation off");
            check_allocation_start(island, spill);
            checked_spill = true;
        }
        void* root = keel_island_get_root(island);
        check(keel_island_freeze(island) == island && keel_island_get_root(island) == root,
              "freeze preserves the accepted root");
        keel_island_release_frozen(island);
    }
    check(checked_spill && checked_oversized, "exercise a jittered normal chunk, oversized chunk and an aligned spill");
}

static int64_t exercise_mixed_alignment(keel_mem_obs_mode_t mode, int64_t budget) {
    keel_mem_set_obs_mode(mode);
    keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(budget);
    check(mgr != NULL, "create a manager for mixed alignment accounting");
    for (unsigned i = 0; i < 2048; ++i) {
        size_t bytes = 17 + (i * 193 % 2001);
        void* ptr = i % 3 ? keel_chunk_mgr_alloc_bytes(mgr, bytes) : keel_chunk_mgr_alloc(mgr, bytes).ptr;
        check(ptr && offset_in_chunk(ptr) % (i % 3 ? 16 : 64) == 0,
              "logical boundaries preserve mixed alignments and budget");
        ((unsigned char*)ptr)[bytes - 1] = 0x5a;
    }
    int64_t used = keel_chunk_mgr_stats(mgr).used_bytes;
    keel_chunk_mgr_dispose(mgr);
    return used;
}

static void test_budget(void) {
    const size_t budget_chunks = 16;
    const int64_t budget_bytes = budget_chunks * KEEL_CHUNK_SIZE;
    const keel_mem_obs_mode_t modes[] = {KEEL_MEM_CENSUS, KEEL_MEM_SAFE_RECLAIM};
    for (size_t mode = 0; mode < sizeof(modes) / sizeof(modes[0]); ++mode) {
        keel_mem_set_obs_mode(modes[mode]);
        bool saw_jittered_spill = false;
        for (int repeat = 0; repeat < 32; ++repeat) {
            keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(budget_bytes);
            check(mgr != NULL, "create a manager with an exact chunk budget");
            for (size_t i = 0; i < budget_chunks; ++i) {
                keel_managed_ref_t large = keel_chunk_mgr_alloc(mgr, 60 * 1024);
                keel_managed_ref_t small = keel_chunk_mgr_alloc(mgr, 4032);
                check(large.ptr && small.ptr, "jitter cannot charge an extra logical header");
                if (keel_chunk_from_ptr(small.ptr) != keel_chunk_from_ptr(large.ptr)) {
                    keel_chunk_birth_t birth = {0};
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

    int64_t expected = exercise_mixed_alignment(KEEL_MEM_OBS_OFF, 64 * KEEL_CHUNK_SIZE);
    check(exercise_mixed_alignment(KEEL_MEM_CENSUS, expected) == expected,
          "observation preserves logical byte accounting");
}

static TEST_NOINLINE keel_managed_ref_t allocate_growth_site(keel_chunk_mgr_t* mgr) {
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 64);
    /* Keep this frame in the sampled stack in optimized builds. */
#if defined(_MSC_VER)
    _ReadWriteBarrier();
#else
    __atomic_signal_fence(__ATOMIC_SEQ_CST);
#endif
    return ref;
}

static volatile unsigned caller_marker;

static TEST_NOINLINE keel_managed_ref_t primary_site(keel_chunk_mgr_t* mgr) {
    keel_managed_ref_t ref = allocate_growth_site(mgr);
    caller_marker = 1;
    return ref;
}

static TEST_NOINLINE keel_managed_ref_t fixed_stride_site(keel_chunk_mgr_t* mgr) {
    keel_managed_ref_t ref = allocate_growth_site(mgr);
    caller_marker = 2;
    return ref;
}

static void test_mixed_attribution(keel_chunk_mgr_t* mgr, keel_mem_obs_mode_t mode) {
    const size_t stride = (KEEL_CHUNK_SIZE - chunk_start) / 64;
    const unsigned expected_chunks = 192;
    unsigned counts[KEEL_MEM_PC_SLOTS + 1] = {0};
    bool primary[KEEL_MEM_PC_SLOTS + 1] = {0};
    bool offsets[KEEL_MEM_MAX_START_OFFSET / 64 + 1] = {0};
    unsigned growths = 0;
    keel_chunk_hdr_t* chunk = mgr->chunk;
    keel_mem_set_obs_mode(mode);
    for (size_t i = 0; i < expected_chunks * stride; ++i) {
        size_t slot = i % stride;
        bool noise = slot == 0 || slot >= stride - KEEL_MEM_MAX_START_OFFSET / 64;
        keel_managed_ref_t ref = noise ? fixed_stride_site(mgr) : primary_site(mgr);
        check(ref.ptr != NULL, "allocate the mixed workload within its original budget");
        keel_chunk_hdr_t* current = keel_chunk_from_ptr(ref.ptr);
        if (current == chunk) continue;
        chunk = current;
        ++growths;
        if (mode == KEEL_MEM_OBS_OFF) {
            check(noise, "without jitter every chunk boundary hits the fixed-stride site");
            continue;
        }

        keel_chunk_birth_t birth = {0};
        check(keel_mem_chunk_birth(ref, &birth) && birth.pc_stack_id > 0 &&
                  birth.pc_stack_id <= KEEL_MEM_PC_SLOTS, "attribute every new chunk");
        check(birth.start_offset <= KEEL_MEM_MAX_START_OFFSET && birth.start_offset % 64 == 0,
              "random start offset stays within the aligned range");
        offsets[birth.start_offset / 64] = true;
        const uint32_t id = birth.pc_stack_id;
        check(counts[id] == 0 || primary[id] == !noise, "the PC stack distinguishes both callers");
        primary[id] = !noise;
        ++counts[id];
    }
    check(growths >= expected_chunks - 1, "exercise enough true physical growths");
    if (mode != KEEL_MEM_OBS_OFF) {
        size_t top = 0;
        unsigned distinct_offsets = 0;
        for (size_t i = 1; i < sizeof(counts) / sizeof(counts[0]); ++i) {
            if (counts[i] > counts[top]) top = i;
        }
        for (size_t i = 0; i < sizeof(offsets) / sizeof(offsets[0]); ++i) {
            distinct_offsets += offsets[i];
        }
        check(top && primary[top] && counts[top] > growths / 2,
              "the primary caller wins Top-1 against noise at both ends of the stride");
        check(distinct_offsets > 1, "growth uses varying offsets");
    }
}

enum { depot_threads = 8, depot_keys = 64 };

typedef struct {
    keel_os_mutex_t mutex;
    keel_os_cond_t ready;
    unsigned remaining;
    uint32_t results[depot_threads][depot_keys];
    unsigned free_slots;
    uint32_t last_ids[depot_threads];
} Depot;

typedef struct {
    Depot* depot;
    unsigned index;
} DepotWorker;

static void depot_arrive_and_wait(Depot* depot) {
    keel_os_mutex_lock(&depot->mutex);
    if (--depot->remaining == 0) {
        keel_os_cond_broadcast(&depot->ready);
    }
    while (depot->remaining != 0) {
        keel_os_cond_wait(&depot->ready, &depot->mutex, 0);
    }
    keel_os_mutex_unlock(&depot->mutex);
}

static Stack stack_for(unsigned key) {
    return (Stack){{0x10000, 0x20000, 0x30000, 0x40000 + key}};
}

static Stack fill_stack(unsigned key) {
    return (Stack){{1, 2, 3, 1 + key}};
}

static void intern_shared_stacks(void* ctx) {
    DepotWorker* worker = ctx;
    Depot* depot = worker->depot;
    unsigned t = worker->index;
    depot_arrive_and_wait(depot);
    for (unsigned i = 0; i < depot_keys; ++i) {
        unsigned key = (i + t) % depot_keys;
        Stack pcs = stack_for(key);
        uint32_t id = keel_mem_pc_intern(pcs.frames);
        check_stack(id, &pcs);
        depot->results[t][key] = id;
    }
}

static void intern_last_stacks(void* ctx) {
    DepotWorker* worker = ctx;
    Depot* depot = worker->depot;
    unsigned t = worker->index;
    Stack stack = fill_stack(depot->free_slots - 2 + t % 2);
    depot_arrive_and_wait(depot);
    depot->last_ids[t] = keel_mem_pc_intern(stack.frames);
    check_stack(depot->last_ids[t], &stack);
}

static void test_depot_concurrency_and_overflow(void) {
    Depot depot = {0};
    check(keel_os_mutex_init(&depot.mutex), "initialize depot start mutex");
    check(keel_os_cond_init(&depot.ready), "initialize depot start condition");
    depot.remaining = depot_threads;
    keel_os_thread_t workers[depot_threads];
    DepotWorker args[depot_threads];
    for (unsigned t = 0; t < depot_threads; ++t) {
        args[t] = (DepotWorker){&depot, t};
        check(keel_os_thread_start(&workers[t], intern_shared_stacks, &args[t]), "start shared-stack worker");
    }
    for (unsigned t = 0; t < depot_threads; ++t) keel_os_thread_join(workers[t]);
    for (unsigned t = 0; t < depot_threads; ++t) {
        check(memcmp(depot.results[t], depot.results[0], sizeof(depot.results[0])) == 0,
              "concurrent equal stacks share one ID");
    }

    const Stack short_stack = {{0x1234, 0, 0, 0}};
    check_stack(keel_mem_pc_intern(short_stack.frames), &short_stack);

    bool occupied[KEEL_MEM_PC_SLOTS + 1] = {0};
    Stack pcs = {0};
    unsigned free_slots = 0;
    for (uint32_t id = 1; id <= KEEL_MEM_PC_SLOTS; ++id) {
        occupied[id] = keel_mem_pc_lookup(id, pcs.frames);
        free_slots += !occupied[id];
    }
    for (unsigned i = 0; i < free_slots - 2; ++i) {
        Stack stack = fill_stack(i);
        uint32_t id = keel_mem_pc_intern(stack.frames);
        check(id > 0 && id <= KEEL_MEM_PC_SLOTS && !occupied[id], "all 2048 slots accept distinct stacks");
        occupied[id] = true;
    }
    depot.free_slots = free_slots;
    depot.remaining = depot_threads;
    for (unsigned t = 0; t < depot_threads; ++t) {
        check(keel_os_thread_start(&workers[t], intern_last_stacks, &args[t]), "start last-slot worker");
    }
    for (unsigned t = 0; t < depot_threads; ++t) keel_os_thread_join(workers[t]);
    check(depot.last_ids[0] != depot.last_ids[1], "the final two slots accept two distinct stacks under contention");
    for (unsigned t = 2; t < depot_threads; ++t) {
        check(depot.last_ids[t] == depot.last_ids[t % 2], "last-slot contention preserves established IDs");
    }
    Stack missing = fill_stack(free_slots);
    check(keel_mem_pc_intern(missing.frames) == KEEL_MEM_PC_OVERFLOW &&
              keel_mem_pc_intern(missing.frames) == KEEL_MEM_PC_OVERFLOW &&
              !keel_mem_pc_lookup(KEEL_MEM_PC_OVERFLOW, pcs.frames), "overflow uses one stable unresolved ID");
    for (unsigned i = 0; i < depot_keys; ++i) {
        Stack stack = stack_for(i);
        check(keel_mem_pc_intern(stack.frames) == depot.results[0][i], "a full table preserves every existing ID");
    }

    keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(3 * KEEL_CHUNK_SIZE);
    check(mgr && keel_chunk_mgr_alloc(mgr, 60 * 1024).ptr, "fill a chunk with a full PC depot");
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 60 * 1024);
    keel_chunk_birth_t birth = {0};
    check(keel_mem_chunk_birth(ref, &birth) && birth.pc_stack_id == KEEL_MEM_PC_OVERFLOW,
          "growth keeps its certificate when its stack falls in the overflow bucket");
    keel_chunk_mgr_dispose(mgr);
    keel_os_cond_destroy(&depot.ready);
    keel_os_mutex_destroy(&depot.mutex);
}

int main(void) {
    test_growth_and_lifetime();
    test_allocation_start();
    test_budget();

    const int64_t budget = 192 * KEEL_CHUNK_SIZE;
    keel_chunk_mgr_t* baseline = keel_chunk_mgr_create(budget);
    check(baseline != NULL, "create a baseline arena");
    test_mixed_attribution(baseline, KEEL_MEM_OBS_OFF);
    keel_chunk_mgr_dispose(baseline);

    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(budget);
    check(arena != NULL, "create an observed arena");
    test_mixed_attribution(arena, KEEL_MEM_CENSUS);
    keel_chunk_mgr_dispose(arena);

    keel_island_t* island = keel_island_create(budget);
    check(island != NULL, "create an observed freezeable arena");
    test_mixed_attribution(island->chunk_mgr, KEEL_MEM_SAFE_RECLAIM);
    keel_island_release_frozen(keel_island_freeze(island));

    test_depot_concurrency_and_overflow();
    keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
    keel_chunk_pool_reclaim_idle();
    return 0;
}
