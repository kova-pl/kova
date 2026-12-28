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
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_coro.h"
#include "kova/runtime/rt_internal.h"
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

extern keel_managed_ref_t keel_mem_alloc_from(keel_chunk_mgr_t* mgr, size_t size, size_t alignment, uint64_t caller_pc);
extern void* keel_mem_alloc_aligned_from(keel_chunk_mgr_t* mgr, size_t size, size_t alignment, uint64_t caller_pc);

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

static void test_reclaim_levels(void) {
    check(KEEL_OBS_UNAVAILABLE == 2 &&
              keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L1, NULL) == KEEL_OBS_UNAVAILABLE,
          "reserved L1 is unavailable");
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L0, NULL) == KEEL_OBS_OK, "clear existing caches");
    keel_island_t* live = keel_island_create(KEEL_CHUNK_SIZE);
    check(live != NULL, "create live island");
    unsigned char* payload = keel_chunk_mgr_alloc(live->chunk_mgr, 64).ptr;
    check(payload != NULL, "allocate live payload");
    *payload = 42;
    keel_island_t* idle = keel_island_create(KEEL_CHUNK_SIZE);
    check(idle && keel_chunk_mgr_alloc(idle->chunk_mgr, 64).ptr, "create idle arena cache work");
    keel_island_destroy(idle);
    check(keel_chunk_pool_cached_count() > 0, "arena destruction populated the cache");
    const size_t checked_out = keel_global_chunk_pool_stats().checked_out;
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L0, NULL) == KEEL_OBS_OK &&
              keel_chunk_pool_cached_count() == 0 &&
              keel_global_chunk_pool_stats().checked_out == checked_out && *payload == 42,
          "L0 releases idle chunks and preserves live allocations");
    keel_island_destroy(live);
}

typedef struct {
    keel_island_t* imported;
    keel_island_t* owner;
    unsigned cleanup_step;
} CancelCase;

static uint64_t island_refs(const keel_island_t* island) {
    return atomic_load_explicit(&island->island_refs, memory_order_seq_cst);
}

static void unpin_on_cancel(void* arg, keel_cleanup_reason_t reason) {
    CancelCase* test = arg;
    check(reason == KEEL_CLEANUP_CANCEL && test->cleanup_step == 0 && island_refs(test->imported) == 2,
          "unpin cleanup runs before destruction");
    keel_island_unpin_mut(test->owner, 31);
    ++test->cleanup_step;
}

static void destroy_owner(void* arg, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_island_destroy(arg);
}

static void after_owner_cleanup(void* arg, keel_cleanup_reason_t reason) {
    CancelCase* test = arg;
    check(reason == KEEL_CLEANUP_CANCEL && test->cleanup_step == 1 && island_refs(test->imported) == 1,
          "island destruction releases its frozen import between the two cleanups");
    ++test->cleanup_step;
}

static void run_cancel_case(void* arg) {
    CancelCase* test = arg;
    keel_cleanup_node_t after = {0}, destroy = {0}, unpin = {0};
    keel_cleanup_node_t* mark = keel_cleanup_top();
    keel_cleanup_push(&after, KEEL_CLEANUP_KIND_DEFER, after_owner_cleanup, test);
    test->owner = keel_island_create(KEEL_CHUNK_SIZE);
    check(test->owner && keel_island_import_frozen(test->owner, test->imported) == keel_island_get_root(test->imported),
          "retain a frozen island until cancellation");
    keel_cleanup_push(&destroy, KEEL_CLEANUP_KIND_USING, destroy_owner, test->owner);
    keel_island_pin_mut(test->owner, 31);
    keel_cleanup_push(&unpin, KEEL_CLEANUP_KIND_ISLAND_UNPIN, unpin_on_cancel, test);

    uint64_t shield = keel_cancel_shield_enter(1000000000);
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L2, NULL) == KEEL_OBS_OK &&
              !keel_task_is_canceled() && keel_cleanup_top() == &unpin && test->cleanup_step == 0,
          "L2 latches cancellation without modifying a pinned graph or bypassing the shield");
    keel_cancel_shield_leave(shield);
    check(keel_task_is_canceled() &&
              keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L2, NULL) == KEEL_OBS_OK && keel_task_is_canceled(),
          "L2 remains sticky after leaving the shield and on repeat requests");
    keel_cleanup_unwind_to(mark, KEEL_CLEANUP_CANCEL);
    check(keel_cleanup_top() == mark && keel_task_is_canceled() && test->cleanup_step == 2,
          "owner delivers cancellation and restores the cleanup boundary");
}

static void mark_outer_cleanup(void* arg, keel_cleanup_reason_t reason) {
    (void)reason;
    *(bool*)arg = true;
}

static void test_cancel_and_cleanup(void) {
    check(keel_obs_mem_reclaim(KEEL_OBS_MEM_RECLAIM_L2, NULL) == KEEL_OBS_UNAVAILABLE,
          "L2 requires a current execution");
    keel_island_t* island = keel_island_create(KEEL_CHUNK_SIZE);
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(island->chunk_mgr, 64);
    check(ref.ptr != NULL, "create a frozen import for cleanup tracking");
    keel_island_set_root(island, ref.ptr);
    check(keel_island_freeze(island) == island, "freeze the cleanup fixture");
    CancelCase test = {island, NULL, 0};
    keel_local_sched_t* scheduler = keel_local_sched_create(0);
    check(scheduler && keel_local_sched_spawn(scheduler, run_cancel_case, &test) == KEEL_SPAWN_OK &&
              keel_local_sched_wait_idle(scheduler, 0) && test.cleanup_step == 2,
          "run shielded cancellation and cleanup on a real task carrier");
    keel_local_sched_destroy(scheduler);

    keel_cleanup_node_t* mark = keel_cleanup_top();
    bool outer_ran = false;
    keel_cleanup_node_t outer = {0}, destroy = {0};
    keel_cleanup_push(&outer, KEEL_CLEANUP_KIND_DEFER, mark_outer_cleanup, &outer_ran);
    keel_island_t* owner = keel_island_create(KEEL_CHUNK_SIZE);
    check(owner && keel_island_import_frozen(owner, island) == ref.ptr && island_refs(island) == 2,
          "retain a frozen import for normal unwind");
    keel_cleanup_push(&destroy, KEEL_CLEANUP_KIND_USING, destroy_owner, owner);
    keel_cleanup_unwind_to(&outer, KEEL_CLEANUP_NORMAL);
    check(keel_cleanup_top() == &outer && outer.armed && !outer_ran && island_refs(island) == 1,
          "destruction releases the import and preserves the active unwind mark");
    keel_cleanup_unwind_to(mark, KEEL_CLEANUP_NORMAL);
    check(keel_cleanup_top() == mark && outer_ran && island_refs(island) == 1,
          "unwind through the retained mark without destroying the island twice");
    keel_island_release_frozen(island);
}

static void check_stats_unchanged(keel_chunk_mgr_t* mgr, keel_chunk_mgr_stats_t before,
                                  uint64_t gen_before, const char* message) {
    keel_chunk_mgr_stats_t after = keel_chunk_mgr_stats(mgr);
    check(after.used_bytes == before.used_bytes &&
              after.live_objects == before.live_objects &&
              after.active_borrows == before.active_borrows &&
              mgr->generation == gen_before,
          message);
}

static void check_physical_range(keel_chunk_mgr_t* mgr, void* ptr, size_t size,
                                 size_t expected_align, const char* message) {
    check(ptr != NULL, message);
    check(((uintptr_t)ptr % expected_align) == 0, message);
    check(keel_chunk_validate((keel_managed_ref_t){ptr, mgr->generation}), message);
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ptr);
    check(hdr != NULL && hdr->mgr_id == mgr->mgr_id && hdr->generation == mgr->generation, message);
    uintptr_t base = (uintptr_t)hdr;
    uintptr_t start = (uintptr_t)ptr;
    check(start >= base + (uintptr_t)hdr->arena_first_offset, message);
    check((start - base) + size <= (size_t)hdr->used_bytes, message);
    if (size > 0) {
        unsigned char* bytes = (unsigned char*)ptr;
        bytes[0] = 0xa5;
        bytes[size - 1] = 0x5a;
        check(bytes[0] == 0xa5 && bytes[size - 1] == 0x5a, message);
    }
}

static keel_chunk_mgr_stats_t run_alignment_accounting_sequence(keel_mem_obs_mode_t mode) {
    keel_mem_set_obs_mode(mode);
    keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(16 * KEEL_CHUNK_SIZE);
    check(mgr != NULL, "create manager for alignment accounting consistency");
    keel_managed_ref_t r0 = keel_chunk_mgr_alloc(mgr, 61440);
    check_physical_range(mgr, r0.ptr, 61440, 64, "accounting sequence 61440 object");
    keel_managed_ref_t r1 = keel_chunk_mgr_alloc(mgr, 61441);
    check_physical_range(mgr, r1.ptr, 61441, 64, "accounting sequence 61441 object");
    void* b0 = keel_chunk_mgr_alloc_bytes(mgr, 61440);
    check_physical_range(mgr, b0, 61440, 16, "accounting sequence 61440 bytes");
    void* a0 = keel_chunk_mgr_alloc_aligned(mgr, 61440, 4096);
    check_physical_range(mgr, a0, 61440, 4096, "accounting sequence 61440 aligned 4096");
    keel_managed_ref_t r2 = keel_chunk_mgr_alloc(mgr, KEEL_CHUNK_SIZE - chunk_start);
    check_physical_range(mgr, r2.ptr, KEEL_CHUNK_SIZE - chunk_start, 64, "accounting sequence exact 1-page oversized");
    keel_managed_ref_t r3 = keel_chunk_mgr_alloc(mgr, KEEL_CHUNK_SIZE - chunk_start + 1);
    check_physical_range(mgr, r3.ptr, KEEL_CHUNK_SIZE - chunk_start + 1, 64, "accounting sequence 2-page oversized");
    keel_chunk_mgr_stats_t stats = keel_chunk_mgr_stats(mgr);
    keel_chunk_mgr_dispose(mgr);
    return stats;
}

static void test_alignment_and_growth_bounds(void) {
    const keel_mem_obs_mode_t modes[] = {KEEL_MEM_OBS_OFF, KEEL_MEM_CENSUS, KEEL_MEM_SAFE_RECLAIM};
    const size_t threshold_sizes[] = {61439, 61440, 61441, 65471, 65472, 65473};
    const size_t large_aligns[] = {128, 4096, 8192};
    const size_t invalid_internal_aligns[] = {0, 3, 24, 48, 63, 65, 128, 4096, 65536, ((size_t)1 << 60)};
    const size_t valid_internal_aligns[] = {1, 8, 16, 32, 64};
    const size_t huge_sizes[] = {
        SIZE_MAX,
        SIZE_MAX - 63,
        (size_t)INT64_MAX,
        (size_t)INT64_MAX - KEEL_CHUNK_SIZE + 1,
    };

    for (size_t m = 0; m < sizeof(modes) / sizeof(modes[0]); ++m) {
        keel_mem_set_obs_mode(modes[m]);

        /* Sufficient-budget matrix: ensures capacity logic is exercised rather than masked by budget. */
        keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(32 * KEEL_CHUNK_SIZE);
        check(mgr != NULL, "create sufficient-budget manager for alignment and growth bounds");
        const uint64_t gen = mgr->generation;

        /* 61440 bytes with regular 64-byte alignment (initial chunk + growth chunk). */
        keel_managed_ref_t reg_first = keel_chunk_mgr_alloc(mgr, 61440);
        check_physical_range(mgr, reg_first.ptr, 61440, 64, "61440 regular 64-byte initial allocation");
        check(offset_in_chunk(reg_first.ptr) == chunk_start, "initial 61440 starts at header end");
        keel_managed_ref_t reg_second = keel_chunk_mgr_alloc(mgr, 61440);
        check_physical_range(mgr, reg_second.ptr, 61440, 64, "61440 regular 64-byte growth allocation");

        /* Threshold neighbors via normal object (64-byte) and byte (16-byte) entries. */
        for (size_t i = 0; i < sizeof(threshold_sizes) / sizeof(threshold_sizes[0]); ++i) {
            size_t sz = threshold_sizes[i];
            keel_managed_ref_t obj = keel_chunk_mgr_alloc(mgr, sz);
            check_physical_range(mgr, obj.ptr, sz, 64, "threshold neighbor object allocation");
            void* raw = keel_chunk_mgr_alloc_bytes(mgr, sz);
            check_physical_range(mgr, raw, sz, 16, "threshold neighbor byte allocation");
        }

        /* 61440 bytes with large alignment: internal entry rejects safely, public aligned entry succeeds. */
        for (size_t i = 0; i < sizeof(large_aligns) / sizeof(large_aligns[0]); ++i) {
            size_t align = large_aligns[i];
            keel_chunk_mgr_stats_t before = keel_chunk_mgr_stats(mgr);
            keel_managed_ref_t rejected = keel_mem_alloc_from(mgr, 61440, align, 0);
            check(rejected.ptr == NULL && rejected.generation == 0,
                  "internal alloc_from rejects unsupported large alignment");
            check_stats_unchanged(mgr, before, gen, "rejected large alignment preserves manager state");

            void* aligned_pub = keel_chunk_mgr_alloc_aligned(mgr, 61440, align);
            check_physical_range(mgr, aligned_pub, 61440, align, "public alloc_aligned satisfies 61440 large alignment");

            void* aligned_from = keel_mem_alloc_aligned_from(mgr, 61440, align, 0);
            check_physical_range(mgr, aligned_from, 61440, align, "alloc_aligned_from satisfies 61440 large alignment");
        }

        /* Invalid alignments at internal entry must fail cleanly without corrupting state. */
        for (size_t i = 0; i < sizeof(invalid_internal_aligns) / sizeof(invalid_internal_aligns[0]); ++i) {
            keel_chunk_mgr_stats_t before = keel_chunk_mgr_stats(mgr);
            keel_managed_ref_t bad = keel_mem_alloc_from(mgr, 61440, invalid_internal_aligns[i], 0);
            check(bad.ptr == NULL && bad.generation == 0, "invalid internal alignment is rejected");
            check_stats_unchanged(mgr, before, gen, "invalid internal alignment preserves manager state");
        }

        /* Valid small power-of-2 alignments at internal entry succeed and preserve bounds. */
        for (size_t i = 0; i < sizeof(valid_internal_aligns) / sizeof(valid_internal_aligns[0]); ++i) {
            size_t align = valid_internal_aligns[i];
            keel_managed_ref_t ok = keel_mem_alloc_from(mgr, 61440, align, 0);
            check_physical_range(mgr, ok.ptr, 61440, align, "supported internal power-of-2 alignment succeeds");
        }

        /* Huge / overflow requests across normal, byte, internal, and aligned entries must not wrap. */
        for (size_t i = 0; i < sizeof(huge_sizes) / sizeof(huge_sizes[0]); ++i) {
            size_t huge = huge_sizes[i];
            keel_chunk_mgr_stats_t before = keel_chunk_mgr_stats(mgr);
            check(keel_chunk_mgr_alloc(mgr, huge).ptr == NULL, "huge object allocation rejected");
            check(keel_chunk_mgr_alloc_bytes(mgr, huge) == NULL, "huge byte allocation rejected");
            check(keel_mem_alloc_from(mgr, huge, 64, 0).ptr == NULL, "huge internal allocation rejected");
            check(keel_chunk_mgr_alloc_aligned(mgr, huge, 4096) == NULL, "huge aligned allocation rejected");
            check_stats_unchanged(mgr, before, gen, "huge allocations preserve manager state");
        }
        {
            keel_chunk_mgr_stats_t before = keel_chunk_mgr_stats(mgr);
            check(keel_chunk_mgr_alloc_aligned(mgr, 61440, ((size_t)1 << 63)) == NULL,
                  "overflowing aligned padding rejected");
            check_stats_unchanged(mgr, before, gen, "overflowing aligned padding preserves manager state");
            check(!keel_island_root_fits_budget(INT64_MAX, SIZE_MAX, 4096), "root_fits_budget rejects huge size");
            check(!keel_island_root_fits_budget(INT64_MAX, 0, SIZE_MAX), "root_fits_budget rejects overflowing padding");
            check(!keel_island_root_fits_budget(INT64_MAX, 64, 48), "root_fits_budget rejects non-power-of-two align");
            check(!keel_island_root_fits_budget(INT64_MAX, 64, 0), "root_fits_budget rejects zero align");
        }

        /* Manager remains healthy for subsequent valid allocations. */
        keel_chunk_mgr_stats_t pre_tail = keel_chunk_mgr_stats(mgr);
        keel_managed_ref_t tail = keel_chunk_mgr_alloc(mgr, 64);
        check_physical_range(mgr, tail.ptr, 64, 64, "manager remains usable after rejected requests");
        check(keel_chunk_mgr_stats(mgr).live_objects == pre_tail.live_objects + 1,
              "live_objects increments cleanly after rejected requests");
        keel_chunk_mgr_dispose(mgr);

        /* Insufficient-budget matrix: failures must leave accounting and existing chunks intact. */
        keel_chunk_mgr_t* tight = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        check(tight != NULL, "create tight-budget manager");
        const uint64_t tight_gen = tight->generation;
        keel_managed_ref_t seed = keel_chunk_mgr_alloc(tight, 61440);
        check_physical_range(tight, seed.ptr, 61440, 64, "tight-budget initial 61440 succeeds");
        keel_chunk_mgr_stats_t tight_before = keel_chunk_mgr_stats(tight);
        check(keel_chunk_mgr_alloc(tight, 61440).ptr == NULL, "second 61440 fails on tight budget");
        check(keel_mem_alloc_from(tight, 61440, 64, 0).ptr == NULL, "internal 61440 fails on tight budget");
        check(keel_mem_alloc_from(tight, 61440, 8192, 0).ptr == NULL, "internal large-align fails on tight budget");
        check(keel_chunk_mgr_alloc_aligned(tight, 61440, 4096) == NULL, "public aligned 61440 fails on tight budget");
        check_stats_unchanged(tight, tight_before, tight_gen, "tight-budget rejections preserve stats");
        keel_managed_ref_t small_fit = keel_chunk_mgr_alloc(tight, 64);
        check_physical_range(tight, small_fit.ptr, 64, 64, "remaining tight budget still serves small alloc");
        keel_chunk_mgr_dispose(tight);
    }

    /* Logical budget accounting stays identical across observation modes. */
    keel_chunk_mgr_stats_t off_stats = run_alignment_accounting_sequence(KEEL_MEM_OBS_OFF);
    keel_chunk_mgr_stats_t census_stats = run_alignment_accounting_sequence(KEEL_MEM_CENSUS);
    keel_chunk_mgr_stats_t safe_stats = run_alignment_accounting_sequence(KEEL_MEM_SAFE_RECLAIM);
    check(off_stats.used_bytes == census_stats.used_bytes &&
              off_stats.live_objects == census_stats.live_objects &&
              off_stats.used_bytes == safe_stats.used_bytes &&
              off_stats.live_objects == safe_stats.live_objects,
          "logical budget accounting matches across observation modes");
}

static void test_oversized_cross_page_validation_and_borrows(void) {
    keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
    keel_chunk_pool_reclaim_idle();
    const size_t baseline_checked_out = keel_global_chunk_pool_stats().checked_out;

    keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(16 * KEEL_CHUNK_SIZE);
    check(mgr != NULL, "create manager for oversized cross-page validation and borrows");
    const uint64_t gen = mgr->generation;

    /* 1. 96 KiB (2-page) oversized allocation: validate first page and subsequent page. */
    const size_t size_96k = 96 * 1024;
    keel_managed_ref_t r96 = keel_chunk_mgr_alloc(mgr, size_96k);
    check(r96.ptr != NULL && r96.generation == gen, "allocate 96 KiB oversized object");
    unsigned char* p96 = (unsigned char*)r96.ptr;
    unsigned char* p96_base = (unsigned char*)keel_chunk_from_ptr(r96.ptr);
    check(p96 == p96_base + chunk_start, "unobserved 96 KiB starts right after chunk header");
    unsigned char* p96_page1 = p96 + KEEL_CHUNK_SIZE;
    unsigned char* p96_page1_same_slot = p96_page1 + 32;
    unsigned char* p96_page1_other_slot = p96_page1 + 64;
    unsigned char* p96_last = p96 + size_96k - 1;
    p96[0] = 0x11;
    p96_page1[0] = 0x22;
    p96_last[0] = 0x33;

    check(keel_chunk_validate(r96), "validate 96 KiB start address");
    check(keel_chunk_validate((keel_managed_ref_t){p96_page1, gen}),
          "validate 96 KiB subsequent page address");
    check(keel_chunk_validate((keel_managed_ref_t){p96_last, gen}),
          "validate 96 KiB final valid byte");

    /* 2. Multi-page (200 KiB, 4 pages) oversized allocation. */
    const size_t size_multi = 200 * 1024;
    keel_managed_ref_t rmulti = keel_chunk_mgr_alloc(mgr, size_multi);
    check(rmulti.ptr != NULL && rmulti.generation == gen, "allocate 200 KiB multi-page object");
    unsigned char* pmulti = (unsigned char*)rmulti.ptr;
    for (size_t page = 0; page < 4; ++page) {
        unsigned char* addr = pmulti + page * KEEL_CHUNK_SIZE;
        *addr = (unsigned char)(0x40 + page);
        check(keel_chunk_validate((keel_managed_ref_t){addr, gen}),
              "validate each page of multi-page oversized object");
    }
    check(keel_chunk_validate((keel_managed_ref_t){pmulti + size_multi - 1, gen}),
          "validate final byte of multi-page oversized object");

    /* 3. Valid align = 65536 allocation lands on a subsequent page of an oversized chunk. */
    const size_t aligned_size = 4096;
    void* aligned64k = keel_chunk_mgr_alloc_aligned(mgr, aligned_size, KEEL_CHUNK_SIZE);
    check(aligned64k != NULL && ((uintptr_t)aligned64k % KEEL_CHUNK_SIZE) == 0,
          "allocate 65536-byte aligned object");
    unsigned char* paligned = (unsigned char*)aligned64k;
    paligned[0] = 0x77;
    paligned[aligned_size - 1] = 0x88;
    check(keel_chunk_validate((keel_managed_ref_t){paligned, gen}),
          "validate 65536-byte aligned address with correct generation");
    check(keel_chunk_validate((keel_managed_ref_t){paligned + aligned_size - 1, gen}),
          "validate end of 65536-byte aligned allocation");
    check(!keel_chunk_validate((keel_managed_ref_t){paligned, gen + 1}),
          "reject 65536-byte aligned address with wrong generation");
    check(keel_borrow_read_begin_ref((keel_managed_ref_t){paligned, gen}),
          "read borrow on 65536-byte aligned address succeeds");
    check(!keel_borrow_write_begin(paligned),
          "write borrow conflicts with read borrow on 65536-byte aligned address");
    keel_borrow_read_end(paligned);

    /* 4. Subsequent page read borrow, same-slot R/W conflict, non-aliasing across pages,
     *    and second borrow after first borrow unlinks the chunk from the arena chain. */
    check(keel_chunk_mgr_stats(mgr).active_borrows == 0, "no active borrows before oversized borrow");
    check(keel_borrow_read_begin_ref((keel_managed_ref_t){p96_page1, gen}),
          "subsequent page read borrow succeeds");
    check(keel_chunk_mgr_stats(mgr).active_borrows == 1,
          "subsequent page read borrow increments active_borrows");

    check(!keel_borrow_write_begin(p96_page1),
          "write borrow on same address conflicts with active read borrow");
    check(!keel_borrow_write_begin(p96_page1_same_slot),
          "write borrow in same 64-byte slot conflicts with active read borrow");
    check(keel_chunk_mgr_stats(mgr).active_borrows == 1,
          "failed write borrow preserves active_borrows");

    /* Different page, identical in-page offset (p96 vs p96_page1), after chunk unlink. */
    check(keel_borrow_write_begin_ref((keel_managed_ref_t){p96, gen}),
          "same in-page offset on another page does not alias and succeeds after unlink");
    check(keel_chunk_mgr_stats(mgr).active_borrows == 2,
          "second borrow on unlinked oversized chunk increments active_borrows");
    check(!keel_borrow_read_begin(p96),
          "read borrow conflicts with write borrow on page 0");
    check(keel_borrow_read_begin(p96_page1),
          "second read borrow on page 1 succeeds after chunk unlink");
    check(keel_chunk_mgr_stats(mgr).active_borrows == 3,
          "third borrow increments active_borrows");

    /* Multi-page non-aliasing: simultaneous write borrows at same in-page offset on pages 1 & 2. */
    unsigned char* pmulti_page1 = pmulti + KEEL_CHUNK_SIZE;
    unsigned char* pmulti_page2 = pmulti + 2 * KEEL_CHUNK_SIZE;
    check(keel_borrow_write_begin_ref((keel_managed_ref_t){pmulti_page1, gen}),
          "write borrow on multi-page page 1 succeeds");
    check(keel_borrow_write_begin_ref((keel_managed_ref_t){pmulti_page2, gen}),
          "write borrow on multi-page page 2 with same in-page offset does not alias");
    keel_borrow_write_end(pmulti_page2);
    keel_borrow_write_end(pmulti_page1);
    check(keel_chunk_mgr_stats(mgr).active_borrows == 3,
          "ending multi-page borrows restores expected active_borrows");

    /* 5. Wrong generation rejected on subsequent page. */
    check(!keel_chunk_validate((keel_managed_ref_t){p96_page1, gen + 1}),
          "reject wrong generation on subsequent page validate");
    check(!keel_borrow_read_begin_ref((keel_managed_ref_t){p96_page1, gen + 1}),
          "reject wrong generation on subsequent page read borrow");
    check(!keel_borrow_write_begin_ref((keel_managed_ref_t){p96_page1_other_slot, gen + 1}),
          "reject wrong generation on subsequent page write borrow");

    /* 6. Header, unused tail, and out-of-span addresses rejected. */
    void* invalid_addrs[] = {
        p96_base,
        p96_base + chunk_start - 1,
        p96 + size_96k,
        p96_base + 2 * KEEL_CHUNK_SIZE - 1,
        p96_base + 2 * KEEL_CHUNK_SIZE,
    };
    for (size_t i = 0; i < sizeof(invalid_addrs) / sizeof(invalid_addrs[0]); ++i) {
        void* bad = invalid_addrs[i];
        check(!keel_chunk_validate((keel_managed_ref_t){bad, gen}),
              "reject header, unused tail, or out-of-span address in validate");
        check(!keel_borrow_read_begin(bad),
              "reject header, unused tail, or out-of-span address in read borrow");
        check(!keel_borrow_write_begin(bad),
              "reject header, unused tail, or out-of-span address in write borrow");
    }

    /* Release two of the three borrows on r96, leaving one active read borrow on page 1. */
    keel_borrow_write_end(p96);
    keel_borrow_read_end(p96_page1);
    check(keel_chunk_mgr_stats(mgr).active_borrows == 1,
          "one active borrow remains on r96 page 1 before dispose");

    /* 7. Dispose with active borrow: reject new borrows, retain physical storage. */
    keel_chunk_mgr_dispose(mgr);
    check(!keel_chunk_validate((keel_managed_ref_t){p96_page1, gen}),
          "retired oversized chunk rejects subsequent-page validation");
    check(!keel_borrow_read_begin(p96_page1),
          "retired oversized chunk rejects new read borrow on subsequent page");
    check(!keel_borrow_write_begin(p96_page1_other_slot),
          "retired oversized chunk rejects new write borrow on subsequent page");
    check(!keel_borrow_read_begin(p96),
          "retired oversized chunk rejects new read borrow on page 0");
    check(keel_global_chunk_pool_stats().checked_out == baseline_checked_out + 1,
          "active subsequent-page borrow retains oversized chunk storage after dispose");
    check(p96[0] == 0x11 && p96_page1[0] == 0x22 && p96_last[0] == 0x33,
          "retained oversized chunk payload remains intact until final borrow ends");

    /* 8. Final borrow end frees oversized chunk and restores checked_out baseline. */
    keel_borrow_read_end(p96_page1);
    check(keel_global_chunk_pool_stats().checked_out == baseline_checked_out,
          "final borrow end releases oversized chunk and restores checked_out baseline");

    /* 9. Island modal/frozen restriction remains enforced on oversized subsequent pages. */
    keel_island_t* island = keel_island_create(4 * KEEL_CHUNK_SIZE);
    check(island != NULL, "create island for oversized modal/frozen borrow check");
    keel_managed_ref_t iref = keel_chunk_mgr_alloc(island->chunk_mgr, size_96k);
    check(iref.ptr != NULL, "allocate 96 KiB oversized object in island");
    unsigned char* ipage1 = (unsigned char*)iref.ptr + KEEL_CHUNK_SIZE;
    *ipage1 = 0x55;
    check(keel_chunk_validate((keel_managed_ref_t){ipage1, iref.generation}),
          "validate island oversized subsequent page");
    check(!keel_borrow_read_begin(ipage1),
          "island modal restriction blocks legacy read borrow on oversized subsequent page");
    check(!keel_borrow_write_begin(ipage1),
          "island modal restriction blocks legacy write borrow on oversized subsequent page");
    keel_island_set_root(island, iref.ptr);
    check(keel_island_freeze(island) == island, "freeze island with oversized chunk");
    check(keel_chunk_validate((keel_managed_ref_t){ipage1, iref.generation}),
          "frozen island oversized subsequent page validates");
    check(!keel_borrow_read_begin(ipage1),
          "frozen island blocks legacy read borrow on oversized subsequent page");
    keel_island_release_frozen(island);
    keel_chunk_pool_reclaim_idle();
    check(keel_global_chunk_pool_stats().checked_out == baseline_checked_out,
          "island cleanup restores checked_out baseline");
}

typedef struct {
    uintptr_t chunk;
    int64_t used_bytes;
    int64_t live_objects;
} test_chunk_mark_t;

extern test_chunk_mark_t keel_chunk_mgr_mark(keel_chunk_mgr_t* mgr);
extern bool keel_chunk_mgr_rewind(keel_chunk_mgr_t* mgr, test_chunk_mark_t saved);

static void test_rewind_reclaims_live_objects(void) {
    keel_mem_set_obs_mode(KEEL_MEM_OBS_OFF);
    keel_chunk_pool_reclaim_idle();

    /* Case A: saved.used_bytes == START (mark at empty start of chunk). */
    {
        keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(16 * KEEL_CHUNK_SIZE);
        check(mgr != NULL, "create manager for rewind live_objects START test");
        const test_chunk_mark_t mark = keel_chunk_mgr_mark(mgr);
        const int64_t baseline_live = keel_chunk_mgr_stats(mgr).live_objects;
        check(baseline_live == 0, "fresh manager starts with zero live_objects");

        for (int round = 0; round < 16; ++round) {
            for (int i = 0; i < 200; ++i) {
                keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 512);
                check(ref.ptr != NULL, "cross-chunk allocation succeeds in START rewind loop");
            }
            check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live + 200,
                  "live_objects reflects 200 allocations before START rewind");
            check(keel_chunk_mgr_rewind(mgr, mark), "START rewind succeeds");
            check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live,
                  "START rewind restores exact live_objects baseline across chunks");
        }
        keel_chunk_mgr_dispose(mgr);
    }

    /* Case B: saved.used_bytes > START (mark near end of initial chunk so tail chunks hold loop allocs). */
    {
        keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(16 * KEEL_CHUNK_SIZE);
        check(mgr != NULL, "create manager for rewind live_objects >START test");
        /* Fill chunk 0 so fewer than 512 bytes remain (START=64, 127*512=65024, used=65088, rem=448). */
        for (int i = 0; i < 127; ++i) {
            keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 512);
            check(ref.ptr != NULL, "seed allocation succeeds before >START mark");
        }
        const test_chunk_mark_t mark = keel_chunk_mgr_mark(mgr);
        const int64_t baseline_live = keel_chunk_mgr_stats(mgr).live_objects;
        check(baseline_live == 127, "baseline live_objects equals seed allocation count");

        for (int round = 0; round < 16; ++round) {
            for (int i = 0; i < 200; ++i) {
                keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 512);
                check(ref.ptr != NULL, "cross-chunk allocation succeeds in >START rewind loop");
            }
            check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live + 200,
                  "live_objects reflects 200 tail-chunk allocations before >START rewind");
            check(keel_chunk_mgr_rewind(mgr, mark), ">START rewind succeeds");
            check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live,
                  ">START rewind restores exact live_objects baseline without drift");
        }
        keel_chunk_mgr_dispose(mgr);
    }

    /* Case C: saved.used_bytes > START with ample free space in mark_hdr (same-chunk + cross-chunk). */
    {
        keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(16 * KEEL_CHUNK_SIZE);
        check(mgr != NULL, "create manager for mid-chunk rewind live_objects test");
        keel_managed_ref_t persistent = keel_chunk_mgr_alloc(mgr, 64);
        check(persistent.ptr != NULL, "persistent prefix allocation succeeds");

        const test_chunk_mark_t mark = keel_chunk_mgr_mark(mgr);
        const int64_t baseline_live = keel_chunk_mgr_stats(mgr).live_objects;
        const int64_t baseline_used = keel_chunk_mgr_stats(mgr).used_bytes;
        check(baseline_live == 1, "mid-chunk baseline live_objects is 1");
        check(mark.used_bytes > (int64_t)chunk_start, "mid-chunk mark has used_bytes > START");
        check(mark.live_objects == 1, "mid-chunk mark captures live_objects == 1");

        /* C1: pure same-chunk allocations + rewind loop (all allocs land inside mark_hdr). */
        for (int round = 0; round < 16; ++round) {
            for (int i = 0; i < 20; ++i) {
                keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 64);
                check(ref.ptr != NULL, "same-chunk scratch allocation succeeds");
            }
            check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live + 20,
                  "live_objects reflects 20 same-chunk allocations before rewind");
            check(keel_chunk_mgr_rewind(mgr, mark), "same-chunk mid-chunk rewind succeeds");
            check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live,
                  "same-chunk mid-chunk rewind restores exact live_objects without drift");
            check(keel_chunk_mgr_stats(mgr).used_bytes == baseline_used,
                  "same-chunk mid-chunk rewind restores exact used_bytes");
        }

        /* C2: mixed same-chunk + tail-chunk allocations + rewind loop. */
        for (int round = 0; round < 16; ++round) {
            for (int i = 0; i < 200; ++i) {
                keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 512);
                check(ref.ptr != NULL, "mixed mark+tail allocation succeeds");
            }
            check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live + 200,
                  "live_objects reflects 200 mixed mark+tail allocations before rewind");
            check(keel_chunk_mgr_rewind(mgr, mark), "mixed mark+tail rewind succeeds");
            check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live,
                  "mixed mark+tail rewind restores exact live_objects without drift");
        }

        /* C3: negative validation rejects tampered live_objects bounds. */
        test_chunk_mark_t bad_neg = mark;
        bad_neg.live_objects = -1;
        check(!keel_chunk_mgr_rewind(mgr, bad_neg), "rewind rejects negative saved.live_objects");

        test_chunk_mark_t bad_over = mark;
        bad_over.live_objects = baseline_live + 1;
        check(!keel_chunk_mgr_rewind(mgr, bad_over), "rewind rejects saved.live_objects > old_live");
        check(keel_chunk_mgr_stats(mgr).live_objects == baseline_live,
              "rejected rewinds preserve live_objects");

        keel_chunk_mgr_dispose(mgr);
    }

    keel_chunk_pool_reclaim_idle();
}

int main(void) {
    test_reclaim_levels();
    test_cancel_and_cleanup();
    test_growth_and_lifetime();
    test_allocation_start();
    test_budget();
    test_alignment_and_growth_bounds();
    test_oversized_cross_page_validation_and_borrows();
    test_rewind_reclaims_live_objects();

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
