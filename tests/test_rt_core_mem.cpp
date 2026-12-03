#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_sim.h"
#include "keel/runtime/rt_test.h"
#include "keel/runtime/rt_types.h"

#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <initializer_list>
#include <memory>
#include <mutex>
#include <semaphore>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_set>
#include <utility>
#include <vector>

#if defined(__APPLE__)
#include <mach/mach.h>
#endif
#if !defined(_WIN32)
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

extern "C" void* keel_arena_create(int64_t capacity);
extern "C" void keel_arena_destroy(void* arena);
extern "C" void* keel_arena_alloc(void* arena, int64_t size);
extern "C" int64_t keel_arena_used(void* arena);
extern "C" int64_t keel_arena_live(void* arena);
extern "C" const char* keel_str_concat(const char* a, const char* b);
extern "C" const char* keel_str_slice_cstr(const char* s, int64_t start, int64_t end);
extern "C" void keel_trap(const char* msg);

static void check(bool ok, const char* message) {
    if (!ok) {
        std::fprintf(stderr, "%s\n", message);
        std::abort();
    }
}

class ArenaTestBarrier {
public:
    explicit ArenaTestBarrier(unsigned participants) : participants_(participants), pending_(participants) {}

    void arrive_and_wait() {
        std::unique_lock lock(mutex_);
        unsigned phase = phase_;
        if (--pending_ == 0) {
            pending_ = participants_;
            ++phase_;
            changed_.notify_all();
        } else {
            changed_.wait(lock, [&] { return phase_ != phase; });
        }
    }

private:
    std::mutex mutex_;
    std::condition_variable changed_;
    const unsigned participants_;
    unsigned pending_;
    unsigned phase_ = 0;
};

static void test_atomic_budget() {
    keel_domain_t domain;
    keel_domain_boot(&domain, 1, 1, 42);
    keel_task_scope_t shared_scope;
    keel_task_scope_init(&shared_scope, &domain, 0, 0, 1);
    std::atomic<unsigned> ready{0}, accepted{0};
    std::vector<std::thread> workers;
    for (unsigned i = 0; i < 4; ++i) {
        workers.emplace_back([&] {
            ready.fetch_add(1);
            while (ready.load() < 4) std::this_thread::yield();
            if (keel_task_budget_charge(&shared_scope, 1)) accepted.fetch_add(1);
        });
    }
    for (auto& worker : workers) worker.join();
    check(accepted == 1 && keel_domain_budget_used(&domain) == 1 &&
              shared_scope.budget_used == 1, "only one thread may charge the last byte");
    check(!keel_task_budget_charge(&shared_scope, INT64_MAX), "oversized charge is rejected");
    check(keel_task_budget_release(&shared_scope, 1) && keel_domain_budget_used(&domain) == 0,
          "budget release balances both ledgers");
    check(!keel_task_budget_release(&shared_scope, 1), "budget must not underflow");
    keel_domain_shutdown(&domain);
    check(!keel_task_budget_charge(&shared_scope, 1), "closed budget rejects charges");
}

static void test_exhausted_scopes_leave_domain_capacity() {
    keel_domain_t domain;
    keel_domain_boot(&domain, 1, 5, 42);
    std::array<keel_task_scope_t, 4> full;
    std::array<std::thread, 4> workers;
    std::atomic<bool> start{false};
    std::atomic<unsigned> ready{0};
    for (size_t i = 0; i < full.size(); ++i) {
        keel_task_scope_init(&full[i], &domain, 0, 0, 1);
        check(keel_task_budget_charge(&full[i], 1), "prime a full scope");
        workers[i] = std::thread([&, i] {
            ready.fetch_add(1);
            while (!start.load()) std::this_thread::yield();
            for (unsigned trial = 0; trial < 20'000; ++trial) {
                check(!keel_task_budget_charge(&full[i], 1), "full scope always rejects an extra byte");
            }
        });
    }
    keel_task_scope_t eligible;
    keel_task_scope_init(&eligible, &domain, 0, 0, 1);
    while (ready.load() < workers.size()) std::this_thread::yield();
    start.store(true);
    for (unsigned trial = 0; trial < 20'000; ++trial) {
        check(keel_task_budget_charge(&eligible, 1) && keel_task_budget_release(&eligible, 1),
              "full scopes cannot claim the eligible scope's final domain byte");
    }
    for (auto& worker : workers) worker.join();
    for (auto& scope : full) check(keel_task_budget_release(&scope, 1), "return primed scope budget");
    check(keel_domain_budget_used(&domain) == 0, "independent ledgers finish balanced");
    keel_domain_shutdown(&domain);
}

static void test_domain_shutdown() {
    keel_domain_t domain;
    keel_domain_boot(&domain, 9, 20, 42);
    keel_task_scope_t scope;
    keel_task_scope_init(&scope, &domain, 0, 0, 0);
    check(keel_task_budget_charge(&scope, 20), "prime domain budget");
    std::vector<int> phases;
    auto hook = [](keel_domain_t* dom, keel_shutdown_phase_t phase, void* arg) {
        auto& observed = *static_cast<std::vector<int>*>(arg);
        check(!keel_domain_accepts_tasks(dom), "admission closes before all callbacks");
        check(keel_domain_budget_used(dom) == 20, "root budget exists through phase 5 callback");
        observed.push_back(phase);
        keel_domain_shutdown(dom);
    };
    for (int phase : {5, 3, 1, 4, 2, 2}) {
        check(keel_domain_on_shutdown(&domain, static_cast<keel_shutdown_phase_t>(phase), hook, &phases),
              "register shutdown callback");
    }
    keel_domain_shutdown(&domain);
    keel_domain_shutdown(&domain);
    check(phases == std::vector<int>({1, 2, 2, 3, 4, 5}) && domain.shutdown_count == 5 &&
              keel_domain_budget_used(&domain) == 0, "all phases run in strict order exactly once");
    check(!keel_domain_on_shutdown(&domain, KEEL_SHUTDOWN_FLUSH_TRACE, hook, &phases),
          "shutdown closes registration");
}

static void test_concurrent_allocator_audit() {
    keel_test_domain_t domain;
    keel_test_domain_init(&domain, 42);
    auto allocator = keel_test_domain_allocator(&domain);
    std::atomic<unsigned> running{4};
    std::array<std::thread, 4> workers;
    for (auto& worker : workers) {
        worker = std::thread([&] {
            for (unsigned i = 0; i < 2000; ++i) {
                keel_alloc_err_t err;
                void* ptr = allocator.alloc(allocator.ctx, {32, 8}, &err);
                check(ptr, "concurrent test allocation");
                allocator.free(allocator.ctx, ptr, 32, 8);
            }
            --running;
        });
    }
    while (running) {
        std::array<char, 512> message{};
        if (!keel_test_domain_audit(&domain, message.data(), message.size())) {
            auto* counts = std::strstr(message.data(), "live_allocations=");
            size_t allocations = 0, bytes = 0;
            check(counts && std::sscanf(counts, "live_allocations=%zu allocated_bytes=%zu",
                                        &allocations, &bytes) == 2 && bytes == allocations * 32,
                  "audit observes allocation and byte counts from the same snapshot");
        }
    }
    for (auto& worker : workers) worker.join();
    check(keel_test_domain_audit(&domain, nullptr, 0), "concurrent allocations are balanced");
}

static void test_fatal_emission() {
    using namespace std::chrono_literals;
    keel_rt_reset_fatal_packet_for_test();
    check(keel_rt_record_fatal_packet("RuntimeTrap", "first", 1, 0), "claim the fatal diagnostic");
    check(!keel_rt_wait_fatal_emitted(), "owner never waits on a reentrant trap");
    std::binary_semaphore waiting{0}, returned{0};
    std::thread competing([&] {
        check(!keel_rt_record_fatal_packet("RuntimeTrap", "second", 1, 0), "second trap loses");
        keel_rt_mark_fatal_emitted();
        waiting.release();
        check(keel_rt_wait_fatal_emitted(), "second OS thread observes emission by the owner");
        returned.release();
    });
    check(waiting.try_acquire_for(2s) && !returned.try_acquire_for(20ms),
          "competing trap waits for diagnostic emission");
    keel_rt_mark_fatal_emitted();
    check(returned.try_acquire_for(2s), "emission releases the competing trap");
    competing.join();
    check(std::strcmp(keel_rt_get_fatal_packet()->message, "first") == 0,
          "published packet stays readable after emission");
    keel_rt_reset_fatal_packet_for_test();
}

static void test_fatal_packet() {
    keel_fault_alloc_t fault;
    keel_fault_alloc_init(&fault, keel_system_allocator(), 0, 0);
    keel_allocator_t allocator = keel_fault_allocator(&fault);
    keel_alloc_err_t err;
    check(!allocator.alloc(allocator.ctx, {16, 8}, &err) && err == KEEL_ALLOC_OOM,
          "fault allocator exhausted");
    keel_rt_reset_fatal_packet_for_test();
    check(!keel_rt_get_fatal_packet(), "fatal packet starts empty");
    std::atomic<unsigned> winner{0};
    std::array<std::thread, 4> workers;
    for (unsigned i = 0; i < workers.size(); ++i) {
        workers[i] = std::thread([&, i] {
            char message[] = "allocation failed";
            if (keel_rt_record_fatal_packet("OOM", message, 56, i + 1)) {
                check(winner.exchange(i + 1) == 0, "first writer is unique");
            }
            message[0] = 'X';
        });
    }
    for (auto& worker : workers) worker.join();
    const keel_fatal_packet_t* packet = keel_rt_get_fatal_packet();
    check(packet && std::strcmp(packet->kind, "OOM") == 0 &&
              std::strcmp(packet->message, "allocation failed") == 0 && packet->domain_id == 56 &&
              packet->task_id == winner.load() && winner != 0 && packet->thread_id != 0 &&
              packet->timestamp_ns != 0 && fault.alloc_count == 0 && fault.injected_failures == 1,
          "capture the first complete packet using preallocated storage");
    check(!keel_rt_record_fatal_packet("other", "later trap", 0, 0), "first packet is immutable");
    keel_rt_reset_fatal_packet_for_test();
}

struct ChunkRace {
    keel_chunk_pool_t pool;
    keel_domain_t domain;
    std::atomic<unsigned> ready{0}, accepted{0}, next_id{0};
    std::array<keel_task_scope_t, 8> scopes;
    std::mutex gate;
    std::unordered_set<void*> live_chunks;
};

static void race_chunks_and_budget(void* arg) {
    auto& race = *static_cast<ChunkRace*>(arg);
    const unsigned id = race.next_id.fetch_add(1);
    uint64_t deadline = keel_monotonic_now_ns() + 10'000'000'000;
    race.ready.fetch_add(1);
    while (race.ready.load() < 8) {
        check(keel_monotonic_now_ns() < deadline, "all four OS threads and four workers reach the race");
        std::this_thread::yield();
    }
    auto& scope = race.scopes[id];
    keel_task_scope_init(&scope, &race.domain, 0, 0, 1);
    if (keel_task_budget_charge(&scope, 1)) race.accepted.fetch_add(1);

    for (unsigned i = 0; i < 512; ++i) {
        auto* raw = static_cast<unsigned char*>(keel_chunk_pool_acquire_64k(&race.pool));
        check(raw && reinterpret_cast<uintptr_t>(raw) % KEEL_CHUNK_SIZE == 0, "aligned chunk lease");
        {
            std::lock_guard lock(race.gate);
            check(race.live_chunks.insert(raw).second, "chunk is never leased twice");
        }
        raw[KEEL_CHUNK_SIZE - 1] = static_cast<unsigned char>(id);
        if (i % 128 == 0) {
            keel_chunk_pool_freeze_64k(&race.pool, raw);
            check(keel_chunk_pool_is_frozen(&race.pool, raw), "freeze holds the live lease");
        }

        keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        auto ref = keel_chunk_mgr_alloc(arena, sizeof(unsigned));
        check(keel_chunk_validate(ref) && keel_borrow_write_begin(ref.ptr), "global arena lease");
        *static_cast<unsigned*>(ref.ptr) = id;
        keel_borrow_write_end(ref.ptr);
        keel_chunk_mgr_dispose(arena);
        check(!keel_chunk_validate(ref), "released arena generation is stale");
        check(raw[KEEL_CHUNK_SIZE - 1] == id, "live raw chunk contents survive concurrent pools");
        {
            std::lock_guard lock(race.gate);
            race.live_chunks.erase(raw);
        }
        keel_chunk_pool_release_64k(&race.pool, raw, false);
        keel_coro_yield();
    }
}

static void test_chunk_and_budget_race() {
    ChunkRace race;
    keel_chunk_pool_init(&race.pool);
    keel_domain_boot(&race.domain, 44, 1024, 1);
    keel_task_scope_t primed;
    keel_task_scope_init(&primed, &race.domain, 0, 0, 0);
    check(keel_task_budget_charge(&primed, 1023), "leave exactly one available byte");
    auto baseline = keel_global_chunk_pool_stats();
    auto* scheduler = keel_ws_sched_create(4, 8);
    check(scheduler && keel_ws_sched_num_workers(scheduler) == 4, "four-work-stealing-worker scheduler");
    for (unsigned i = 0; i < 4; ++i) {
        check(keel_ws_sched_spawn(scheduler, race_chunks_and_budget, &race) == KEEL_SPAWN_OK,
              "enqueue virtual memory racer");
    }
    std::array<std::thread, 4> threads;
    for (auto& thread : threads) thread = std::thread(race_chunks_and_budget, &race);
    for (auto& thread : threads) thread.join();
    check(keel_ws_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 10'000'000'000),
          "drain virtual memory racers");
    auto tasks = keel_ws_sched_stats(scheduler);
    auto stacks = keel_ws_sched_stack_stats(scheduler);
    auto chunks = keel_chunk_pool_stats(&race.pool);
    check(race.accepted == 1 && keel_domain_budget_used(&race.domain) == 1024,
          "one of eight independent scopes charges the final domain byte");
    for (auto& scope : race.scopes) {
        if (scope.budget_used) check(keel_task_budget_release(&scope, 1), "release final byte");
    }
    check(keel_task_budget_release(&primed, 1023) && keel_domain_budget_used(&race.domain) == 0,
          "all race budget charges are returned");
    check(tasks.spawned_total == 4 && tasks.completed_total == 4 && tasks.active_tasks == 0 &&
              stacks.live_stacks == 0, "no leaked virtual tasks or stacks");
    check(race.live_chunks.empty() && chunks.checked_out == 0 && chunks.frozen_chunks == 32 &&
              chunks.total_reused > 0 &&
              keel_global_chunk_pool_stats().checked_out == baseline.checked_out,
          "raw and global chunk pools finish with zero outstanding leases");
    keel_ws_sched_destroy(scheduler);
    keel_chunk_pool_destroy(&race.pool);
    keel_domain_shutdown(&race.domain);
}

static void test_chunk_watermark_and_freeze() {
    keel_chunk_pool_t pool;
    keel_chunk_pool_init(&pool);
    std::array<void*, KEEL_CHUNK_POOL_CAP + 4> chunks{};
    for (auto& chunk : chunks) {
        chunk = keel_chunk_pool_acquire_64k(&pool);
        check(chunk, "watermark chunk allocation");
    }
    for (auto* chunk : chunks) keel_chunk_pool_release_64k(&pool, chunk, false);
    auto stats = keel_chunk_pool_stats(&pool);
    check(stats.cached_chunks == KEEL_CHUNK_POOL_CAP && stats.checked_out == 0,
          "cache respects capacity above watermark");
#if defined(__APPLE__)
    check(stats.lazy_reclaims == KEEL_CHUNK_POOL_CAP - KEEL_CHUNK_POOL_RECLAIM_WATERMARK,
          "MADV_FREE runs on cached leases above the watermark");
#endif
    for (auto& chunk : chunks) {
        chunk = keel_chunk_pool_acquire_64k(&pool);
        check(chunk, "freeze chunk allocation");
        keel_chunk_pool_freeze_64k(&pool, chunk);
        keel_chunk_pool_release_64k(&pool, chunk, true);
    }
    for (auto* chunk : chunks) check(keel_chunk_pool_is_frozen(&pool, chunk), "full quarantine stays isolated");
    auto* another = keel_chunk_pool_acquire_64k(&pool);
    check(another && !keel_chunk_pool_is_frozen(&pool, another), "frozen chunks are never leased");
    keel_chunk_pool_release_64k(&pool, another, false);
    keel_chunk_pool_destroy(&pool);
    stats = keel_chunk_pool_stats(&pool);
    check(stats.cached_chunks == 0 && stats.checked_out == 0 && stats.frozen_chunks == 0,
          "destruction releases all returned chunks");

    keel_chunk_pool_init(&pool);
    auto* outstanding = static_cast<uint8_t*>(keel_chunk_pool_acquire_64k(&pool));
    check(outstanding, "lease outstanding at pool close");
    keel_chunk_pool_destroy(&pool);
    outstanding[0] = 0xa1;
    keel_chunk_pool_freeze_64k(&pool, outstanding);
    check(!keel_chunk_pool_acquire_64k(&pool) && !keel_chunk_pool_is_frozen(&pool, outstanding) &&
              keel_chunk_pool_stats(&pool).checked_out == 1, "closing keeps live leases valid until return");
    keel_chunk_pool_release_64k(&pool, outstanding, true);
    check(keel_chunk_pool_stats(&pool).checked_out == 0, "late return frees the closed pool's lease");

    const auto baseline = keel_global_chunk_pool_stats().checked_out;
    auto* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    auto ref = keel_chunk_mgr_alloc(arena, 64);
    check(keel_borrow_read_begin(ref.ptr), "borrow from live arena");
    keel_chunk_mgr_dispose(arena);
    check(!keel_chunk_validate(ref) && !keel_borrow_read_begin(ref.ptr) &&
              keel_global_chunk_pool_stats().checked_out == baseline + 1,
          "destroy invalidates the arena and defers recycling while a borrow exists");
    keel_borrow_read_end(ref.ptr);
    check(keel_global_chunk_pool_stats().checked_out == baseline, "last borrow returns retired arena");

    std::array<keel_chunk_mgr_t*, KEEL_CHUNK_POOL_CAP + 4> arenas{};
    std::array<keel_managed_ref_t, arenas.size()> retired{};
    for (size_t i = 0; i < arenas.size(); ++i) {
        arenas[i] = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        retired[i] = keel_chunk_mgr_alloc(arenas[i], 64);
        check(keel_chunk_validate(retired[i]), "allocate enough arenas to overflow the chunk cache");
    }
    for (auto* mgr : arenas) keel_chunk_mgr_dispose(mgr);
    for (auto old_ref : retired) check(!keel_chunk_validate(old_ref), "evicted arenas invalidate without reading their pages");
    check(keel_global_chunk_pool_stats().checked_out == baseline, "eviction leaves no checked-out arenas");
}

static void test_chunk_pool_idle_reclaim() {
    keel_chunk_pool_reclaim_idle();
    const auto baseline = keel_global_chunk_pool_stats();
    std::array<keel_chunk_mgr_t*, 12> arenas{};
    for (auto*& arena : arenas) {
        arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        check(arena && keel_chunk_mgr_alloc(arena, 64).ptr, "warm arenas before idle reclaim");
    }
    for (auto* arena : arenas) keel_chunk_mgr_dispose(arena);
    check(keel_chunk_pool_cached_count() >= arenas.size(),
          "retired arenas stay cached until an explicit idle reclaim");
    keel_chunk_pool_reclaim_idle();
    check(keel_chunk_pool_cached_count() == 0, "idle reclaim drops both thread-local and global cache chunks");
    check(keel_global_chunk_pool_stats().checked_out == baseline.checked_out,
          "idle reclaim leaves no checked-out arena leases");

    auto* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    auto ref = keel_chunk_mgr_alloc(arena, sizeof(int));
    check(arena && ref.ptr && keel_chunk_validate(ref),
          "arenas still allocate normally after their idle cache was reclaimed");
    keel_chunk_mgr_dispose(arena);
    keel_chunk_pool_reclaim_idle();
    check(keel_chunk_pool_cached_count() == 0 &&
              keel_global_chunk_pool_stats().checked_out == baseline.checked_out,
          "post-reclaim churn is reclaimed cleanly");
}

#if defined(__APPLE__)
static mach_vm_size_t resident_bytes() {
    mach_task_basic_info_data_t info{};
    mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
    check(task_info(mach_task_self(), MACH_TASK_BASIC_INFO, reinterpret_cast<task_info_t>(&info),
                    &count) == KERN_SUCCESS, "read resident memory");
    return info.resident_size;
}
#elif defined(__linux__)
static uint64_t resident_bytes() {
    auto* statm = std::fopen("/proc/self/statm", "r");
    check(statm, "open resident memory stats");
    unsigned long long total = 0, resident = 0;
    const int fields = std::fscanf(statm, "%llu %llu", &total, &resident);
    std::fclose(statm);
    const long page_size = sysconf(_SC_PAGESIZE);
    check(fields == 2 && page_size > 0, "read resident memory stats");
    return resident * static_cast<uint64_t>(page_size);
}
#endif

static void test_private_arena_reuse() {
    auto* first = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    const auto old = keel_chunk_mgr_alloc(first, sizeof(int));
    check(old.ptr, "allocate a warm private chunk");
    auto* header = keel_chunk_from_ptr(old.ptr);
    keel_chunk_mgr_destroy(first);
    check(!keel_chunk_mgr_alloc(first, 1).ptr && keel_chunk_mgr_stats(first).live_objects == 0 &&
              !keel_chunk_validate(old), "destroy retains a retired handle for ABI callers");
    keel_chunk_mgr_dispose(first);

    const auto baseline = keel_global_chunk_pool_stats();
#if defined(__APPLE__)
    const auto warmed_rss = resident_bytes();
#endif
    for (int cycle = 0; cycle < 100'000; ++cycle) {
        auto* arena = static_cast<keel_chunk_mgr_t*>(keel_arena_create(KEEL_CHUNK_SIZE));
        auto ref = keel_chunk_mgr_alloc(arena, sizeof(int));
        check(arena == first && ref.ptr == old.ptr && ref.generation != old.generation &&
                  reinterpret_cast<uintptr_t>(ref.ptr) % 64 == 0,
              "warm private arenas recycle their aligned chunk and metadata with a new generation");
        check(header->active_borrows == 0 && !header->destroyed,
              "warm creation resets the chunk header");
        *static_cast<int*>(ref.ptr) = cycle;
        keel_arena_destroy(arena);
    }
    const auto after = keel_global_chunk_pool_stats();
    check(after.total_allocated == baseline.total_allocated &&
              after.total_reused == baseline.total_reused + 100'000 &&
              after.checked_out == baseline.checked_out && after.cached_chunks == baseline.cached_chunks,
          "100,000 private cycles reuse the same retained storage");
#if defined(__APPLE__)
    check(resident_bytes() <= warmed_rss + 2 * 1024 * 1024, "warm private arenas keep flat RSS");
#endif
}

static void test_private_arena_promotion() {
    for (int first_use = 0; first_use < 3; ++first_use) {
        const auto baseline = keel_global_chunk_pool_stats().checked_out;
        auto* arena = keel_chunk_mgr_create(3 * KEEL_CHUNK_SIZE);
        auto first = keel_chunk_mgr_alloc(arena, 60 * 1024);
        auto second = keel_chunk_mgr_alloc(arena, 60 * 1024);
        check(first.ptr && second.ptr, "grow a private arena before promotion");
        auto* first_hdr = keel_chunk_from_ptr(first.ptr);
        auto* second_hdr = keel_chunk_from_ptr(second.ptr);
        check(first_hdr != second_hdr, "growth uses a second regular chunk");
        *static_cast<int*>(second.ptr) = 42;

        if (first_use == 0) check(keel_chunk_validate(second), "validate promotes a private arena");
        if (first_use == 1) check(keel_borrow_read_begin(second.ptr), "first read borrow promotes");
        if (first_use == 2) check(keel_borrow_write_begin_ref(second), "first write borrow promotes");
        if (first_use == 0) check(keel_borrow_read_begin_ref(second), "borrow promoted reference");
        check(!keel_borrow_write_begin(second.ptr) &&
                  keel_chunk_mgr_stats(arena).active_borrows == 1, "promotion preserves borrow conflicts");
        keel_chunk_mgr_dispose(arena);
        check(!keel_chunk_validate(first) && !keel_chunk_validate(second) &&
                  !keel_borrow_read_begin_ref(second) &&
                  keel_global_chunk_pool_stats().checked_out == baseline + 1 &&
                  *static_cast<int*>(second.ptr) == 42, "only the borrowed chunk survives retirement");
        if (first_use == 2) keel_borrow_write_end(second.ptr);
        else keel_borrow_read_end(second.ptr);
        check(keel_global_chunk_pool_stats().checked_out == baseline, "last guard returns the retired chunk");
    }
}

static void test_thread_exit_with_cached_and_live_arenas() {
    const auto baseline = keel_global_chunk_pool_stats().checked_out;
    std::thread worker([] {
        // Initialize the cache slot before the root-arena slot.
        auto* arena = keel_chunk_mgr_create(2 * KEEL_CHUNK_SIZE);
        check(arena && keel_chunk_mgr_alloc(arena, 60 * 1024).ptr &&
                  keel_chunk_mgr_alloc(arena, 60 * 1024).ptr, "warm two thread-local chunks");
        keel_chunk_mgr_dispose(arena);
        auto* root = static_cast<keel_chunk_mgr_t*>(keel_mem_current());
        check(root && keel_chunk_mgr_alloc(root, 64).ptr, "leave a live root arena at thread exit");
    });
    worker.join();
    check(keel_global_chunk_pool_stats().checked_out == baseline,
          "thread exit releases a live root arena alongside its cache");
}

static void test_private_arena_thread_caches() {
    constexpr unsigned thread_count = 8;
    constexpr unsigned chunks_per_thread = 3;
    std::array<std::array<keel_chunk_hdr_t*, chunks_per_thread>, thread_count> chunks{};
    std::array<std::thread, thread_count> threads;
    ArenaTestBarrier warm(thread_count + 1);
    const auto baseline = keel_global_chunk_pool_stats();
    for (unsigned id = 0; id < thread_count; ++id) {
        threads[id] = std::thread([&, id] {
            for (unsigned cycle = 0; cycle < 4'000; ++cycle) {
                auto* mgr = keel_chunk_mgr_create(chunks_per_thread * KEEL_CHUNK_SIZE);
                std::array<unsigned*, chunks_per_thread> payloads{};
                for (unsigned i = 0; i < chunks_per_thread; ++i) {
                    auto ref = keel_chunk_mgr_alloc(mgr, 60 * 1024);
                    check(ref.ptr, "private thread grows across multiple chunks");
                    auto* header = keel_chunk_from_ptr(ref.ptr);
                    if (!cycle) chunks[id][i] = header;
                    else {
                        const auto& owned = chunks[id];
                        check(header == owned[0] || header == owned[1] || header == owned[2],
                              "private growth reuses the owning thread's cache");
                    }
                    payloads[i] = static_cast<unsigned*>(ref.ptr);
                    *payloads[i] = (id << 24) | (cycle << 8) | i;
                }
                for (unsigned i = 0; i < chunks_per_thread; ++i) {
                    check(*payloads[i] == ((id << 24) | (cycle << 8) | i), "private payloads stay isolated");
                }
                keel_chunk_mgr_dispose(mgr);
                if (cycle == 0 || cycle == 3'999) {
                    warm.arrive_and_wait();
                    warm.arrive_and_wait();
                }
            }
        });
    }
    warm.arrive_and_wait();
    std::unordered_set<keel_chunk_hdr_t*> unique;
    for (const auto& per_thread : chunks) {
        for (auto* chunk : per_thread) check(unique.insert(chunk).second, "TLS chunks are thread-exclusive");
    }
    const auto warmed = keel_global_chunk_pool_stats();
    check(warmed.checked_out == baseline.checked_out && warmed.cached_chunks >= unique.size(),
          "thread caches account for all returned chunks while workers are live");
    warm.arrive_and_wait();
    warm.arrive_and_wait();
    const auto stable = keel_global_chunk_pool_stats();
    check(stable.total_allocated == warmed.total_allocated &&
              stable.total_reused == warmed.total_reused + thread_count * chunks_per_thread * 3'999,
          "eight threads grow and recycle arenas with no new backing chunks");
    warm.arrive_and_wait();
    for (auto& thread : threads) thread.join();
    const auto after = keel_global_chunk_pool_stats();
    check(after.checked_out == baseline.checked_out && after.cached_chunks <= baseline.cached_chunks &&
              after.total_reused == stable.total_reused, "thread exit drains TLS chunks and keeps reuse accounting");
}

static void test_cross_thread_arena_sharing() {
    constexpr unsigned rounds = 1'000;
    constexpr unsigned allocations = 48;
    ArenaTestBarrier phase(2);
    keel_chunk_mgr_t* arena = nullptr;
    keel_managed_ref_t seed{};
    std::array<keel_managed_ref_t, allocations> local{}, foreign{};
    std::thread other([&] {
        for (unsigned round = 0; round < rounds; ++round) {
            phase.arrive_and_wait();
            for (auto& ref : foreign) {
                ref = keel_chunk_mgr_alloc(arena, sizeof(unsigned));
                check(ref.ptr, "foreign thread allocates from published arena");
                *static_cast<unsigned*>(ref.ptr) = round + 1;
            }
            check(keel_chunk_validate(seed), "foreign thread validates published reference");
            phase.arrive_and_wait();
            phase.arrive_and_wait();
            keel_chunk_mgr_destroy(arena);
            phase.arrive_and_wait();
        }
    });
    for (unsigned round = 0; round < rounds; ++round) {
        arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        seed = keel_chunk_mgr_alloc(arena, sizeof(unsigned));
        check(seed.ptr, "allocate the reference published to the foreign thread");
        phase.arrive_and_wait();
        for (auto& ref : local) {
            ref = keel_chunk_mgr_alloc(arena, sizeof(unsigned));
            check(ref.ptr, "owner continues allocating during foreign promotion");
            *static_cast<unsigned*>(ref.ptr) = 0;
        }
        phase.arrive_and_wait();
        for (unsigned i = 0; i < allocations; ++i) {
            check(keel_chunk_validate(local[i]) && keel_chunk_validate(foreign[i]) &&
                      *static_cast<unsigned*>(local[i].ptr) == 0 &&
                      *static_cast<unsigned*>(foreign[i].ptr) == round + 1,
                  "shared allocation cursors never alias");
        }
        check(keel_chunk_mgr_stats(arena).live_objects == 2 * allocations + 1,
              "foreign allocation promotes the arena and preserves the allocation count");
        phase.arrive_and_wait();
        keel_chunk_mgr_destroy(arena);
        phase.arrive_and_wait();
        check(!keel_chunk_validate(seed) && !keel_chunk_mgr_alloc(arena, 1).ptr,
              "concurrent destruction retires a shared handle once");
        keel_chunk_mgr_dispose(arena);
    }
    other.join();

    arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    seed = keel_chunk_mgr_alloc(arena, 1);
    std::thread destroyer([&] { keel_chunk_mgr_destroy(arena); });
    destroyer.join();
    check(seed.ptr && !keel_chunk_validate(seed) && !keel_chunk_mgr_alloc(arena, 1).ptr,
          "a foreign thread can retire a private arena on its first access");
    keel_chunk_mgr_dispose(arena);
}

static void test_private_retirement_race() {
    constexpr int rounds = 10'000;
    ArenaTestBarrier phase(2);
    keel_managed_ref_t ref{};
    std::thread borrower([&] {
        for (int round = 0; round < rounds; ++round) {
            phase.arrive_and_wait();
            bool borrowed = keel_borrow_read_begin_ref(ref);
            phase.arrive_and_wait();
            check(!keel_chunk_validate(ref) && !keel_borrow_write_begin_ref(ref),
                  "retirement invalidates a reference even after immediate cache reuse");
            if (borrowed) {
                check(*static_cast<const int*>(ref.ptr) == round, "admitted guard pins the retired payload");
                keel_borrow_read_end(ref.ptr);
            }
            phase.arrive_and_wait();
        }
    });
    for (int round = 0; round < rounds; ++round) {
        auto* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        ref = keel_chunk_mgr_alloc(arena, sizeof(int));
        check(ref.ptr, "allocate a reference for retirement race");
        *static_cast<int*>(ref.ptr) = round;
        phase.arrive_and_wait();
        keel_chunk_mgr_dispose(arena);
        auto* replacement = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        auto fresh = keel_chunk_mgr_alloc(replacement, sizeof(int));
        check(fresh.ptr, "allocate a replacement while a stale lookup may still run");
        *static_cast<int*>(fresh.ptr) = -1;
        phase.arrive_and_wait();
        phase.arrive_and_wait();
        keel_chunk_mgr_dispose(replacement);
    }
    borrower.join();
}

static void test_scoped_strings() {
    const auto baseline = keel_global_chunk_pool_stats();
    check(!keel_mem_has_scoped_arena(), "ambient carrier has no scoped arena");
    auto* heap = keel_rt_alloc_cstr(8);
    check(heap && !keel_rt_alloc_cstr(SIZE_MAX), "heap string allocation checks overflow");
    std::free(heap);

#if defined(__APPLE__)
    mach_vm_size_t warmed_rss = 0;
#endif
    uint64_t warmed_chunks = 0;
    for (int iteration = 0; iteration < 20'000; ++iteration) {
        auto* arena = static_cast<keel_chunk_mgr_t*>(keel_arena_create(400 * 1024));
        keel_mem_push(arena);
        check(keel_mem_has_scoped_arena(), "pushed arena receives string allocations");
        auto* joined = keel_str_concat("scoped", " string");
        check(std::strcmp(joined, "scoped string") == 0 &&
                  keel_chunk_validate({const_cast<char*>(joined), arena->generation}),
              "concatenation uses the scoped arena");
        for (int i = 0; i < 3; ++i) {
            auto ref = keel_chunk_mgr_alloc(arena, 60 * 1024);
            check(keel_chunk_validate(ref) && ref.generation == arena->generation,
                  "arena grows across regular chunks");
            std::memset(ref.ptr, i, 60 * 1024);
        }
        auto direct = keel_chunk_mgr_alloc(arena, 96 * 1024);
        check(keel_chunk_validate(direct), "arena validates direct oversized allocations");
        std::memset(direct.ptr, 'x', 96 * 1024);
        check(!keel_rt_alloc_cstr(256 * 1024) && keel_chunk_mgr_stats(arena).live_objects == 5,
              "exceeding the scoped budget does not fall back to the heap");
        const bool hold_borrow = iteration == 0;
        if (hold_borrow) {
            check(keel_borrow_read_begin_ref(direct) &&
                      keel_chunk_mgr_stats(arena).active_borrows == 1,
                  "borrow a direct allocation");
        }
        keel_mem_pop();
        keel_arena_destroy(arena);
        check(!keel_chunk_validate(direct) && !keel_mem_has_scoped_arena(),
              "retirement invalidates direct references and restores the ambient scope");
        if (hold_borrow) {
            check(static_cast<const char*>(direct.ptr)[96 * 1024 - 1] == 'x' &&
                      keel_global_chunk_pool_stats().checked_out == baseline.checked_out + 1,
                  "a borrowed direct block stays alive through retirement");
            keel_borrow_read_end(direct.ptr);
        }
        auto after = keel_global_chunk_pool_stats();
        check(after.checked_out == baseline.checked_out, "each request returns all chunk leases");
        if (iteration == 999) {
            warmed_chunks = after.total_allocated;
#if defined(__APPLE__)
            warmed_rss = resident_bytes();
#endif
        }
        if (iteration >= 1000) {
            check(after.total_allocated == warmed_chunks, "steady state reuses the same regular chunks");
        }
    }
#if defined(__APPLE__)
    check(resident_bytes() <= warmed_rss + 4 * 1024 * 1024, "scoped strings and direct blocks keep flat RSS");
#endif
}

static void coroutine_scope_churn_task(void*) {
    for (int iteration = 0; iteration < 50'000; ++iteration) {
        auto* outer = static_cast<keel_chunk_mgr_t*>(keel_arena_create(400 * 1024));
        auto* inner = static_cast<keel_chunk_mgr_t*>(keel_arena_create(200 * 1024));
        keel_mem_push(outer);
        check(keel_mem_has_scoped_arena() && keel_mem_scoped_arena() == outer,
              "coroutine scope installs its outer arena");
        auto* outer_text = keel_str_concat("outer", " text");
        check(keel_chunk_validate({const_cast<char*>(outer_text), outer->generation}),
              "coroutine string allocation uses the outer arena");
        keel_mem_push(inner);
        auto* inner_text = keel_str_concat("inner", " text");
        check(keel_mem_scoped_arena() == inner &&
                  keel_chunk_validate({const_cast<char*>(inner_text), inner->generation}),
              "nested coroutine scope installs and uses the inner arena");
        keel_ctx_push(iteration % 7 + 1, inner_text);
        check(keel_ctx_get(iteration % 7 + 1) == inner_text, "coroutine context lookup follows nesting");
        keel_ctx_pop(iteration % 7 + 1);
        check(keel_ctx_get(iteration % 7 + 1) == nullptr, "coroutine context pop restores the outer view");
        keel_mem_pop();
        check(keel_mem_scoped_arena() == outer, "coroutine scope pop restores the outer arena");
        keel_mem_pop();
        check(!keel_mem_has_scoped_arena(), "coroutine scope pop restores the ambient arena");
        keel_arena_destroy(inner);
        keel_arena_destroy(outer);
    }

    // Exercise the dynamically spilled tiers beyond the inline capacities.
    std::array<keel_chunk_mgr_t*, 12> arenas{};
    for (auto& arena : arenas) {
        arena = static_cast<keel_chunk_mgr_t*>(keel_arena_create(KEEL_CHUNK_SIZE));
        keel_mem_push(arena);
    }
    check(keel_mem_scoped_arena() == arenas.back(), "coroutine arena stack spills past the inline tier");
    for (size_t i = arenas.size(); i > 0; --i) {
        check(keel_mem_scoped_arena() == arenas[i - 1], "spilled arena pops in stack order");
        keel_mem_pop();
    }
    check(!keel_mem_has_scoped_arena(), "spilled arena stack unwinds completely");
    for (auto* arena : arenas) keel_arena_destroy(arena);
    for (uint64_t id = 1; id <= 20; ++id) keel_ctx_push(id, reinterpret_cast<const void*>(id));
    for (uint64_t id = 20; id > 0; --id) {
        check(keel_ctx_get(id) == reinterpret_cast<const void*>(id),
              "coroutine context stack spills past the inline tier");
        keel_ctx_pop(id);
    }
    check(keel_ctx_get(1) == nullptr, "spilled context stack unwinds completely");
}

static void test_coroutine_scoped_arena_churn() {
    const auto baseline = keel_global_chunk_pool_stats();
    keel_local_sched_t* scheduler = keel_local_sched_create(0);
    check(scheduler, "create local scheduler for coroutine scope churn");
    check(keel_local_sched_spawn(scheduler, coroutine_scope_churn_task, nullptr) == KEEL_SPAWN_OK,
          "spawn coroutine scope churn");
    check(keel_local_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 30'000'000'000),
          "coroutine scope churn drains");
    auto stats = keel_local_sched_stats(scheduler);
    check(stats.spawned_total == 1 && stats.completed_total == 1 && stats.active_tasks == 0,
          "coroutine scope churn completes exactly one task");
    keel_local_sched_destroy(scheduler);
    check(keel_global_chunk_pool_stats().checked_out == baseline.checked_out,
          "50,000 coroutine scope cycles leak no chunk leases");
}

static void test_scoped_string_scalar_helpers() {
    auto* arena = static_cast<keel_chunk_mgr_t*>(keel_arena_create(KEEL_CHUNK_SIZE));
    keel_mem_push(arena);
    const char* slice = keel_str_slice_cstr("abcdef", 1, 4);
    check(std::strcmp(slice, "bcd") == 0 &&
              keel_chunk_validate({const_cast<char*>(slice), arena->generation}),
          "string slices use the active scoped arena");
    check(keel_str_byte_at_known("abcdef", 6, 2) == 'c' &&
              keel_str_byte_at_known("abcdef", 6, 6) == -1 &&
              keel_str_byte_at_known("abcdef", -1, 0) == -1,
          "known-length byte loads bounds-check without strlen");
    int64_t buffer = keel_buf_new();
    check(buffer != 0, "create scoped helper buffer");
    keel_buf_push_str(buffer, "taken");
    const char* taken = keel_buf_take_str(buffer);
    check(std::strcmp(taken, "taken") == 0 && taken != keel_buf_as_str(buffer) &&
              keel_chunk_validate({const_cast<char*>(taken), arena->generation}),
          "buffer take copies into the active arena");
    keel_buf_free(buffer);
    keel_mem_pop();
    keel_arena_destroy(arena);
    check(!keel_chunk_validate({const_cast<char*>(slice), arena->generation}) &&
              !keel_chunk_validate({const_cast<char*>(taken), arena->generation}),
          "scoped string helper results retire with the arena");
    const int64_t wall = keel_wall_now_ns();
    check(wall > 1'700'000'000'000'000'000LL, "wall clock reports Unix epoch nanoseconds");
}

static void test_scoped_byte_alignment() {
    auto* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    keel_mem_push(arena);
    auto* first = keel_rt_alloc_cstr(5);
    auto* second = keel_rt_alloc_cstr(6);
    auto object = keel_chunk_mgr_alloc(arena, 5);
    auto* last = keel_rt_alloc_cstr(7);
    check(first && second && object.ptr && last &&
              reinterpret_cast<uintptr_t>(first) % 16 == 0 && second == first + 16 &&
              reinterpret_cast<uintptr_t>(object.ptr) % 64 == 0 &&
              last == static_cast<char*>(object.ptr) + 64,
          "strings pack at 16 bytes and managed allocations retain their own aligned slots");
    std::strcpy(first, "first");
    std::strcpy(second, "second");
    std::strcpy(last, "last");
    check(keel_chunk_validate({second, object.generation}) && keel_borrow_write_begin_ref(object),
          "packed strings validate and managed allocations remain borrowable");
    std::memset(object.ptr, 0xab, 5);
    keel_borrow_write_end(object.ptr);
    check(std::strcmp(first, "first") == 0 && std::strcmp(second, "second") == 0 &&
              std::strcmp(last, "last") == 0, "managed writes leave adjacent strings intact");
    keel_mem_pop();
    keel_chunk_mgr_dispose(arena);
    check(!keel_chunk_validate({second, object.generation}), "packed strings retire with their arena");
}

static void test_scoped_string_buffers() {
    const auto baseline = keel_global_chunk_pool_stats().checked_out;
    const std::string payload(2'048, 'x');
    int64_t heap = keel_buf_new();
    check(heap && std::strcmp(keel_buf_as_str(heap), "") == 0, "heap buffer begins NUL-terminated");
    keel_buf_push_i64(heap, 0);
    keel_buf_push_byte(heap, ':');
    keel_buf_push_i64(heap, INT64_MAX);
    check(std::strcmp(keel_buf_as_str(heap), "0:9223372036854775807") == 0 && keel_buf_clear(heap) == 0,
          "decimal formatting handles zero and the maximum signed integer");
    keel_buf_push_str(heap, "heap");

    auto* outer = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    auto* inner = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    keel_mem_push(outer);
    int64_t scoped = keel_buf_new();
    auto* initial = keel_buf_as_str(scoped);
    check(scoped && initial[0] == '\0' &&
              keel_chunk_from_ptr(initial) == outer->chunk &&
              keel_chunk_from_ptr(reinterpret_cast<void*>(static_cast<uintptr_t>(scoped))) == outer->chunk,
          "new scopes allocate both the buffer handle and initial bytes in the arena");
    keel_buf_push_str(scoped, "prefix");
    keel_buf_push_byte(scoped, ':');
    keel_buf_push_i64(scoped, INT64_MIN);

    keel_mem_push(inner);
    auto inner_before = keel_chunk_mgr_stats(inner);
    auto outer_before = keel_chunk_mgr_stats(outer);
    keel_buf_push_str(scoped, payload.c_str());
    keel_buf_push_str(heap, payload.c_str());
    keel_buf_push_str(heap, keel_buf_as_str(heap));
    auto* expanded = keel_buf_as_str(scoped);
    auto* heap_text = keel_buf_as_str(heap);
    check(expanded != initial && std::string(expanded) == "prefix:-9223372036854775808" + payload &&
              std::string(heap_text) == "heap" + payload + "heap" + payload,
          "growth preserves initialized bytes, aliased input, and the terminator");
    check(keel_chunk_mgr_stats(inner).used_bytes == inner_before.used_bytes &&
              keel_chunk_mgr_stats(outer).used_bytes > outer_before.used_bytes &&
              keel_chunk_validate({const_cast<char*>(expanded), outer->generation}) &&
              !keel_chunk_validate({const_cast<char*>(heap_text), inner->generation}),
          "growth keeps the allocator selected at construction across nested scopes");
    keel_buf_free(heap);
    keel_mem_pop();
    keel_chunk_mgr_dispose(inner);

    check(keel_buf_clear(scoped) == 0 && expanded[0] == '\0', "scoped clear reuses its backing span");
    keel_buf_push_str(scoped, "reused");
    auto before_free = keel_chunk_mgr_stats(outer);
    keel_buf_free(scoped);
    check(std::strcmp(expanded, "reused") == 0 &&
              keel_chunk_mgr_stats(outer).used_bytes == before_free.used_bytes,
          "scoped free leaves the returned string valid until arena teardown");
    auto generation = outer->generation;
    keel_mem_pop();
    keel_chunk_mgr_dispose(outer);
    check(!keel_chunk_validate({const_cast<char*>(expanded), generation}) &&
              keel_global_chunk_pool_stats().checked_out == baseline, "arena teardown reclaims the buffer storage");
}

static void test_slab_generations_and_borrows() {
    auto before = keel_global_chunk_pool_stats().checked_out;
    auto* pool = keel_pool_mgr_create(30'000);
    check(pool, "create fixed-size slab pool");
    auto first = keel_pool_mgr_alloc_raw(pool);
    check(first.ptr && keel_pool_mgr_validate(pool, first), "first slot validates");
    check(keel_pool_mgr_free_raw(pool, first) && !keel_pool_mgr_validate(pool, first),
          "freed generation immediately invalidates");
    auto current = keel_pool_mgr_alloc_raw(pool);
    check(current.ptr == first.ptr && current.generation == first.generation + 1 &&
              !keel_pool_mgr_validate(pool, first) && !keel_pool_mgr_free_raw(pool, first),
          "same address is reused with a new generation");
    check(!keel_borrow_read_begin_ref(first) && !keel_borrow_write_begin_ref(first),
          "stale references cannot borrow a reused slot");
    check(keel_borrow_read_begin_ref(current) && !keel_borrow_write_begin_ref(current),
          "current reference acquires a shared borrow");
    keel_borrow_read_end(current.ptr);
    check(keel_borrow_write_begin_ref(current) && !keel_pool_mgr_free_raw(pool, current),
          "generation-checked writer pins the current slot");
    keel_borrow_write_end(current.ptr);

    auto second = keel_pool_mgr_alloc_raw(pool);
    auto third = keel_pool_mgr_alloc_raw(pool);
    auto stats = keel_pool_mgr_stats(pool);
    check(stats.slab_count == 2 && stats.capacity == 4 && stats.live_objects == 3 &&
              stats.total_reused == 1, "slab grows at slot capacity");

    std::binary_semaphore reading(0), stop_reading(0), writing(0), stop_writing(0);
    std::thread contender([&] {
        check(keel_borrow_read_begin(current.ptr), "foreign shared borrow acquired");
        reading.release();
        stop_reading.acquire();
        keel_borrow_read_end(current.ptr);
        check(keel_borrow_write_begin(current.ptr), "exclusive borrow after both readers exit");
        writing.release();
        stop_writing.acquire();
        keel_borrow_write_end(current.ptr);
    });
    reading.acquire();
    check(keel_borrow_read_begin(current.ptr) && !keel_borrow_write_begin(current.ptr) &&
              !keel_pool_mgr_free_raw(pool, current) && !keel_pool_mgr_destroy(pool) &&
              keel_pool_mgr_stats(pool).active_borrows == 2,
          "two readers exclude writers, recycling and destruction");
    keel_borrow_read_end(current.ptr);
    stop_reading.release();
    writing.acquire();
    check(!keel_borrow_read_begin(current.ptr) && !keel_borrow_write_begin(current.ptr) &&
              keel_pool_mgr_stats(pool).active_borrows == 1,
          "a writer excludes all other borrows on its slot");
    check(keel_borrow_write_begin(second.ptr), "separate slab slots can be borrowed independently");
    keel_borrow_write_end(second.ptr);
    stop_writing.release();
    contender.join();

    check(keel_pool_mgr_free_raw(pool, current) && keel_pool_mgr_free_raw(pool, second) &&
              keel_pool_mgr_free_raw(pool, third) && keel_pool_mgr_stats(pool).live_objects == 0,
          "all slab slots returned");
    check(keel_pool_mgr_destroy(pool) && keel_global_chunk_pool_stats().checked_out == before,
          "slab pool returns its chunks");
}

constexpr uint64_t context_key = 17;

#ifdef _MSC_VER
__declspec(noinline)
#else
[[gnu::noinline]]
#endif
static std::thread::id running_thread() {
    return std::this_thread::get_id();
}

struct BlockedWorker {
    std::binary_semaphore entered{0}, leave{0};
    std::thread::id id;
};

static void block_worker(void* arg) {
    auto& worker = *static_cast<BlockedWorker*>(arg);
    check(!keel_ctx_get(context_key), "other tasks do not see a pushed typed context");
    worker.id = running_thread();
    worker.entered.release();
    check(worker.leave.try_acquire_for(std::chrono::seconds(10)), "worker release timed out");
}

struct ContextMigration {
    keel_ws_sched_t* scheduler;
    BlockedWorker original_worker;
    std::binary_semaphore migrated{0};
    std::thread::id from, to;
};

static void migrate_context(void* arg) {
    auto& test = *static_cast<ContextMigration*>(arg);
    auto* original_frame = keel_current_frame();
    auto* outer = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    auto* inner = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    check(outer && inner && !original_frame->mem_mgr && !keel_ctx_get(context_key),
          "virtual thread starts without the parent's scoped memory or typed context");
    int first = 1, second = 2;
    keel_mem_push(outer);
    keel_ctx_push(context_key, &first);
    keel_mem_push(inner);
    keel_ctx_push(context_key, &second);
    test.from = running_thread();
    check(keel_ws_sched_spawn(test.scheduler, block_worker, &test.original_worker) == KEEL_SPAWN_OK,
          "queue a blocker on the original worker");
    keel_coro_yield();
    test.to = running_thread();
    check(test.from != test.to && keel_mem_current() == inner &&
              keel_current_frame()->mem_mgr == inner && keel_ctx_get(context_key) == &second,
          "nested memory and typed context survive a worker migration");
    keel_ctx_pop(context_key);
    keel_mem_pop();
    check(keel_mem_current() == outer && keel_ctx_get(context_key) == &first, "pop restores outer scopes");
    keel_mem_pop();
    keel_ctx_pop(context_key);
    check(keel_current_frame() == original_frame && !keel_mem_has_scoped_arena() &&
              !keel_ctx_get(context_key), "last pop restores the original carrier frame");
    keel_chunk_mgr_dispose(inner);
    keel_chunk_mgr_dispose(outer);
    test.migrated.release();
}

static void test_os_task_inherited_arena() {
    struct {
        keel_chunk_mgr_t* arena;
        int* allocation;
    } test{keel_chunk_mgr_create(KEEL_CHUNK_SIZE), nullptr};
    auto* scheduler = keel_os_sched_create(1);
    check(test.arena && scheduler, "create OS task and parent arena");
    keel_mem_push(test.arena);
    auto child = [](void* arg) {
        auto& state = *static_cast<decltype(test)*>(arg);
        check(keel_mem_current() == state.arena, "OS task uses its inherited arena");
        auto ref = keel_chunk_mgr_alloc(static_cast<keel_chunk_mgr_t*>(keel_mem_current()), sizeof(int));
        check(ref.ptr, "allocate inside the OS task");
        state.allocation = static_cast<int*>(ref.ptr);
        *state.allocation = 42;
    };
    check(keel_os_sched_spawn(scheduler, child, &test) == KEEL_SPAWN_OK, "spawn OS task");
    keel_mem_pop();
    keel_os_sched_destroy(scheduler);
    check(keel_chunk_mgr_stats(test.arena).live_objects == 1 && *test.allocation == 42,
          "inherited allocation survives OS task exit");
    keel_chunk_mgr_dispose(test.arena);
}

static void test_migrating_context() {
    auto baseline = keel_global_chunk_pool_stats().checked_out;
    int value = 1;
    keel_ctx_push(context_key, &value);
    auto* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    keel_mem_push(arena);
    auto* scheduler = keel_ws_sched_create(2, 4);
    check(scheduler && arena && keel_mem_current() == arena && keel_ctx_get(context_key) == &value,
          "ordinary OS thread retains TLS context behavior");
    BlockedWorker other_worker;
    check(keel_ws_sched_spawn(scheduler, block_worker, &other_worker) == KEEL_SPAWN_OK &&
              other_worker.entered.try_acquire_for(std::chrono::seconds(10)), "reserve the stealing worker");
    ContextMigration migration{};
    migration.scheduler = scheduler;
    check(keel_ws_sched_spawn(scheduler, migrate_context, &migration) == KEEL_SPAWN_OK &&
              migration.original_worker.entered.try_acquire_for(std::chrono::seconds(10)),
          "original worker takes its locally queued blocker");
    other_worker.leave.release();
    check(migration.migrated.try_acquire_for(std::chrono::seconds(10)) &&
              migration.from == migration.original_worker.id && migration.to == other_worker.id,
          "the other worker stole the task");
    migration.original_worker.leave.release();
    keel_ws_sched_destroy(scheduler);
    check(keel_mem_current() == arena && keel_ctx_get(context_key) == &value, "worker contexts stay isolated");
    keel_mem_pop();
    keel_ctx_pop(context_key);
    keel_chunk_mgr_dispose(arena);

    std::thread raw([] { check(keel_mem_current(), "lazy OS thread root arena"); });
    raw.join();
    check(keel_global_chunk_pool_stats().checked_out == baseline, "TLS arena returned at OS thread exit");

    auto root_task = [](void*) {
        auto* root = keel_mem_current();
        check(root, "lazy domain root arena for an unscoped virtual thread");
        keel_coro_yield();
        check(keel_mem_current() == root, "unscoped virtual thread sees stable root arena");
    };
    scheduler = keel_ws_sched_create(2, 4);
    check(scheduler && keel_ws_sched_spawn(scheduler, root_task, nullptr) == KEEL_SPAWN_OK,
          "spawn unscoped root task");
    keel_ws_sched_destroy(scheduler);
    check(keel_global_chunk_pool_stats().checked_out == baseline + 1, "virtual root lives until domain teardown");
    keel_rt_domain_shutdown();
    check(keel_global_chunk_pool_stats().checked_out == baseline, "phase five returns the domain root arena");
}

static void test_shared_root_string() {
    const char8_t utf8[] = u8"πshared🙂Keel memory across CPU cores漢字";
    constexpr size_t len = sizeof(utf8) - 1;
    bool ok = false;
    keel_str_t shared = keel_str_from_utf8(reinterpret_cast<const uint8_t*>(utf8), len, &ok);
    check(ok && keel_str_len(shared) == len, "construct a process-arena UTF-8 string");
    std::array<std::thread, 4> workers;
    std::atomic<bool> start{false};
    for (auto& worker : workers) {
        worker = std::thread([owned = keel_str_retain(shared), &start, &utf8] {
            while (!start.load(std::memory_order_acquire)) std::this_thread::yield();
            for (unsigned i = 0; i < 20'000; ++i) {
                auto clone = keel_str_retain(owned);
                bool sliced = false;
                auto large_slice = keel_str_slice(clone, 2, len - 6, &sliced);
                check(sliced && keel_str_len(large_slice) == len - 8 &&
                          keel_str_data(&large_slice) == keel_str_data(&owned) + 2,
                      "large UTF-8 slice views the original buffer");
                keel_str_release(clone);
                auto short_slice = keel_str_slice(owned, 0, 2, &sliced);
                check(sliced && keel_str_len(short_slice) == 2 &&
                          std::memcmp(keel_str_data(&short_slice), utf8, 2) == 0 &&
                          std::memcmp(keel_str_data(&large_slice), utf8 + 2, len - 8) == 0,
                      "shared bytes remain immutable after cloning and slicing");
                keel_str_release(large_slice);
                keel_str_release(short_slice);
            }
            keel_str_release(owned);
        });
    }
    keel_str_release(shared);
    start.store(true, std::memory_order_release);
    for (auto& worker : workers) worker.join();
}

struct TimerRecord {
    keel_manual_clock_t* clock;
    int marker;
    std::vector<int>* order;
    std::vector<int64_t>* times;
    TimerRecord* chained{};
};

static void record_timer(void* arg) {
    auto& timer = *static_cast<TimerRecord*>(arg);
    timer.order->push_back(timer.marker);
    timer.times->push_back(keel_manual_clock_now(timer.clock));
    if (timer.chained) {
        check(keel_manual_clock_schedule(timer.clock, 2, record_timer, timer.chained), "schedule during callback");
    }
}

static void test_manual_clock_and_audit() {
    keel_test_domain_t td;
    keel_test_domain_init(&td, 19);
    std::array<char, 384> err{};
    check(keel_test_domain_audit(&td, err.data(), err.size()), "fresh TestDomain is clean");
    std::vector<int> order;
    std::vector<int64_t> times;
    TimerRecord chained{&td.clock, 3, &order, &times};
    TimerRecord first{&td.clock, 1, &order, &times, &chained};
    TimerRecord second{&td.clock, 2, &order, &times};
    TimerRecord fourth{&td.clock, 4, &order, &times};
    TimerRecord fifth{&td.clock, 5, &order, &times};
    check(keel_manual_clock_schedule(&td.clock, 10, record_timer, &fourth) &&
              keel_manual_clock_schedule(&td.clock, 5, record_timer, &first) &&
              keel_manual_clock_schedule(&td.clock, 10, record_timer, &fifth) &&
              keel_manual_clock_schedule(&td.clock, 5, record_timer, &second),
          "register staggered and equal deadlines out of order");
    auto cancelled = keel_manual_clock_schedule_timer(&td.clock, 6, record_timer, &fifth);
    check(cancelled && keel_manual_clock_cancel(&td.clock, cancelled) &&
              !keel_manual_clock_cancel(&td.clock, cancelled), "cancel one exact timer registration");
    check(!keel_test_domain_audit(&td, err.data(), err.size()) && std::strstr(err.data(), "pending_timers=4"),
          "audit counts outstanding clock registrations");
    check(keel_manual_clock_advance(&td.clock, 4) == 0 &&
              keel_manual_clock_advance(&td.clock, 9) == 5 &&
              order == std::vector<int>({1, 2, 3, 4, 5}) &&
              times == std::vector<int64_t>({5, 5, 7, 10, 10}) &&
              keel_manual_clock_now(&td.clock) == 13, "equal deadlines are FIFO and callbacks observe firing time");
    for (int i = 0; i < 128; ++i) {
        check(keel_manual_clock_schedule(&td.clock, 1, nullptr, nullptr) &&
                  keel_manual_clock_advance(&td.clock, 1) == 1, "fired timers release their queue slots");
    }

    auto alloc = keel_test_domain_allocator(&td);
    keel_alloc_err_t allocation_error;
    void* ptr = alloc.alloc(alloc.ctx, {48, 16}, &allocation_error);
    check(ptr && allocation_error == KEEL_ALLOC_OK, "tracked allocation");
    check(alloc.try_resize(alloc.ctx, ptr, 48, 16, 32), "resize tracked allocation");
    check(!alloc.realloc(alloc.ctx, ptr, 32, 16, SIZE_MAX, &allocation_error) &&
              allocation_error == KEEL_ALLOC_OOM, "failed realloc preserves tracked allocation");
    check(!keel_test_domain_audit(&td, err.data(), err.size()) &&
              std::strstr(err.data(), "live_allocations=1 allocated_bytes=32"),
          "leaked allocation and exact bytes are reported");
    ptr = alloc.realloc(alloc.ctx, ptr, 32, 16, 64, &allocation_error);
    check(ptr && allocation_error == KEEL_ALLOC_OK, "grow tracked allocation");
    alloc.free(alloc.ctx, ptr, 64, 16);
    ptr = alloc.realloc(alloc.ctx, nullptr, 0, 16, 16, &allocation_error);
    check(ptr && !alloc.realloc(alloc.ctx, ptr, 16, 16, 0, &allocation_error) &&
              allocation_error == KEEL_ALLOC_OK, "track realloc creation and release");

    keel_task_scope_t scope;
    keel_task_scope_init(&scope, &td.domain, 0, 0, 32);
    check(keel_task_budget_charge(&scope, 9) &&
              !keel_test_domain_audit(&td, err.data(), err.size()) && std::strstr(err.data(), "budget_bytes=9"),
          "unreleased task budget is reported");
    check(keel_task_budget_release(&scope, 9), "return test domain budget");

    auto* scheduler = keel_ws_sched_create(1, 1);
    check(scheduler, "create the audited scheduler");
    keel_test_domain_watch_scheduler(&td, scheduler);
    BlockedWorker outstanding;
    check(keel_ws_sched_spawn(scheduler, block_worker, &outstanding) == KEEL_SPAWN_OK &&
              outstanding.entered.try_acquire_for(std::chrono::seconds(10)), "hold one live task");
    check(!keel_test_domain_audit(&td, err.data(), err.size()) &&
              std::strstr(err.data(), "scheduled_tasks=1 live_stacks=1"), "audit observes real task and stack leases");
    std::array<char, 1024> snapshot{};
    keel_test_domain_audit_json(&td, snapshot.data(), snapshot.size());
    check(std::strstr(snapshot.data(), "\"scheduled_tasks\":1,\"live_stacks\":1"),
          "JSON reports the same scheduler and stack counts");
    outstanding.leave.release();
    check(keel_ws_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 10'000'000'000),
          "drain audited task");
    check(keel_test_domain_audit(&td, err.data(), err.size()) && err[0] == '\0',
          "all audited resources are clean");
    keel_test_domain_watch_scheduler(&td, nullptr);
    keel_ws_sched_destroy(scheduler);
    keel_domain_shutdown(&td.domain);
}

static std::string allocation_audit_json(const keel_test_domain_t& td) {
    std::string json(keel_test_domain_audit_json(&td, nullptr, 0) + 32, '\0');
    json.resize(keel_test_domain_audit_json(&td, json.data(), json.size()));
    check(!json.empty() && json.back() == '}', "audit emits a complete JSON envelope");
    return json;
}

static void set_track_alloc_env(const char* category) {
#if defined(_WIN32)
    check(_putenv_s("KEEL_TRACK_ALLOC", category ? category : "") == 0, "set allocation tracking environment");
#else
    check((category ? setenv("KEEL_TRACK_ALLOC", category, 1) : unsetenv("KEEL_TRACK_ALLOC")) == 0,
          "set allocation tracking environment");
#endif
}

static void test_allocation_tracking_environment() {
    const char* original = std::getenv("KEEL_TRACK_ALLOC");
    const bool was_set = original != nullptr;
    const std::string saved = original ? original : "";
    keel_test_domain_t td{};
    set_track_alloc_env("heap");
    keel_test_domain_init(&td, 19);
    auto allocator = keel_test_domain_allocator(&td);
    void* ptr = allocator.alloc(allocator.ctx, {16, 8}, nullptr);
    check(ptr && allocation_audit_json(td).contains("\"category\":\"heap\",\"bytes\":16"),
          "TestDomain enables the allocation category selected by the environment");
    allocator.free(allocator.ctx, ptr, 16, 8);
    keel_domain_shutdown(&td.domain);

    set_track_alloc_env("iobuf");
    keel_test_domain_init(&td, 19);
    auto json = allocation_audit_json(td);
    check(json.contains("\"status\":\"partial\"") && json.contains("\"uninstrumented_iobuf\"") &&
              !json.contains("\"uninstrumented_pin\""), "audit identifies the requested uninstrumented category");
    check(keel_alloc_track_enable("all"), "select all tracking categories");
    keel_alloc_track_disable();
    json = allocation_audit_json(td);
    check(json.contains("\"status\":\"partial\"") && json.contains("\"uninstrumented_iobuf\"") &&
              json.contains("\"uninstrumented_pin\""), "audit retains missing coverage from the capture window");
    keel_domain_shutdown(&td.domain);
    keel_alloc_track_reset();
    set_track_alloc_env(was_set ? saved.c_str() : nullptr);
}

static void test_domain_resource_tracking() {
    keel_test_domain_t td{}, other{};
    keel_test_domain_init(&td, 23);
    keel_test_domain_init(&other, 23);
    check(keel_alloc_track_enable("all"), "enable native resource tracking");
    const auto site = [](const void* resource) {
        return "\"resource_id\":" + std::to_string(reinterpret_cast<uintptr_t>(resource)) + ",";
    };
    auto* frame = keel_current_frame();
    auto* previous_domain = frame->domain;
    frame->domain = &td.domain;
    auto* parent = keel_island_create(4 * KEEL_CHUNK_SIZE);
    auto* child = keel_island_create(4 * KEEL_CHUNK_SIZE);
    auto cold = keel_cold_err_new("tracked", "cold error", 1);
    auto context = keel_cold_err_context(cold, "context", "more details", 2);
    check(parent && child && cold && context, "create tracked islands, chunks and cold error blocks");
    auto* root = keel_chunk_mgr_alloc(child->chunk_mgr, KEEL_CHUNK_SIZE).ptr;
    check(root, "allocate an oversized island chunk");
    keel_island_set_root(child, root);
    const auto child_site = site(child);
    const auto parent_site = site(parent);
    const auto root_chunk_site = site(keel_chunk_from_ptr(root));
    const auto cold_site = site(reinterpret_cast<const void*>(cold));
    const auto context_site = site(reinterpret_cast<const void*>(context));

    frame->domain = &other.domain;
    auto* cacheable = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    check(cacheable, "create another domain's arena");
    const auto cache_site = site(cacheable->chunk);
    auto json = allocation_audit_json(td);
    check(json.contains("\"clean\":false") && json.contains(child_site) && json.contains(parent_site) &&
              json.contains(root_chunk_site) && json.contains(cold_site) && json.contains(context_site) &&
              !json.contains(cache_site) && json.contains("\"category\":\"chunk\",\"bytes\":131072") &&
              json.contains("\"category\":\"island\"") && json.contains("\"category\":\"cold_err\"") &&
              !json.contains("\"uninstrumented_chunk\"") && !json.contains("\"uninstrumented_island\"") &&
              !json.contains("\"uninstrumented_cold_err\""),
          "audit attributes live native resources and oversized bytes to their creation domain");
    json = allocation_audit_json(other);
    check(json.contains(cache_site) && !json.contains(child_site) && !json.contains(cold_site),
          "domains with the same seed keep their own allocation sites");

    struct Adoption {
        keel_island_t* parent;
        keel_island_t* child;
        void* root;
    } adoption{parent, child, root};
    auto adopt = +[](void* arg) {
        auto& a = *static_cast<Adoption*>(arg);
        check(keel_island_adopt(a.parent, a.child) == a.root, "adopt the tracked island on another task");
    };
    auto* scheduler = keel_ws_sched_create(1, 1);
    check(scheduler && keel_ws_sched_spawn(scheduler, adopt, &adoption) == KEEL_SPAWN_OK &&
              keel_ws_sched_wait_idle(scheduler, keel_monotonic_now_ns() + UINT64_C(5000000000)),
          "run the adoption on a virtual thread");
    keel_ws_sched_destroy(scheduler);
    json = allocation_audit_json(td);
    check(!json.contains(child_site) && json.contains(root_chunk_site) && json.contains("\"transferred\":true"),
          "adoption releases the consumed island and transfers its chunks with provenance");

    keel_alloc_track_disable();
    keel_chunk_mgr_dispose(cacheable);
    keel_cold_err_free(context);
    keel_island_release_frozen(keel_island_freeze(parent));
    check(allocation_audit_json(td).contains("\"clean\":true") &&
              allocation_audit_json(other).contains("\"clean\":true"),
          "cross-domain teardown and cached arena retirement release all sites after disable");
    keel_alloc_track_reset();
    frame->domain = previous_domain;
    keel_domain_shutdown(&td.domain);
    keel_domain_shutdown(&other.domain);
}

static void test_public_test_domain_frame_binding() {
    const char* original = std::getenv("KEEL_TRACK_ALLOC");
    const bool was_set = original != nullptr;
    const std::string saved = original ? original : "";
    keel_alloc_track_disable();
    keel_alloc_track_reset();
    set_track_alloc_env("island");
    auto* frame = keel_current_frame();
    auto* previous_domain = frame->domain;

    const int64_t outer = keel_std_test_domain_create(31);
    auto* outer_td = reinterpret_cast<keel_test_domain_t*>(static_cast<intptr_t>(outer));
    check(outer && frame->domain == &outer_td->domain,
          "public TestDomain.create binds the current frame domain");

    auto* island = keel_island_create(4 * KEEL_CHUNK_SIZE);
    check(island, "allocate a mutable island through the bound frame domain");
    const auto island_site = "\"resource_id\":" +
        std::to_string(reinterpret_cast<uintptr_t>(island)) + ",";
    const std::string json(keel_std_test_domain_audit_json(outer));
    check(json.contains("\"clean\":false") && json.contains(island_site) &&
              json.contains("\"category\":\"island\"") && !json.contains("\"uninstrumented_island\""),
          "public TestDomain attributes MutIsland allocations without manual frame wiring");

    const int64_t inner = keel_std_test_domain_create(32);
    auto* inner_td = reinterpret_cast<keel_test_domain_t*>(static_cast<intptr_t>(inner));
    check(inner && frame->domain == &inner_td->domain, "nested create binds the inner domain");
    keel_std_test_domain_destroy(inner);
    check(frame->domain == &outer_td->domain, "nested destroy restores the outer domain");

    keel_island_destroy(island);
    keel_std_test_domain_destroy(outer);
    check(frame->domain == previous_domain, "outer destroy restores the previous frame domain");

    keel_alloc_track_disable();
    keel_alloc_track_reset();
    set_track_alloc_env(was_set ? saved.c_str() : nullptr);
}

static void test_allocation_sites_and_audit_json() {
    keel_alloc_track_disable();
    keel_alloc_track_reset();
    keel_test_domain_t td, other;
    keel_test_domain_init(&td, 42);
    keel_test_domain_init(&other, 42);
    auto alloc = keel_test_domain_allocator(&td);
    auto other_alloc = keel_test_domain_allocator(&other);
    void* untracked = alloc.alloc(alloc.ctx, {7, 8}, nullptr);
    check(untracked, "make an allocation while tracking is disabled");
    keel_alloc_track_entry_t entry{};
    keel_alloc_track_summary_t summary{};
    check(keel_alloc_track_snapshot(&summary, &entry, 1) == 0 && !summary.enabled_mask,
          "disabled tracking leaves the side table empty");
    auto json = allocation_audit_json(td);
    check(json.contains("\"status\":\"partial\"") && json.contains("\"heap_sites\"") &&
              json.contains("\"live_allocations\":1,\"allocated_bytes\":7"),
          "disabled attribution preserves aggregate audit counts and reports missing sites");
    alloc.free(alloc.ctx, untracked, 7, 8);

    check(keel_alloc_track_enable("heap") && !keel_alloc_track_enable("unknown"), "validate category selection");
    keel_alloc_track_record(17, 3, KEEL_ALLOC_TRACK_CHUNK, 65536, 9);
    void* block = alloc.alloc(alloc.ctx, {48, 16}, nullptr);
    void* unrelated = other_alloc.alloc(other_alloc.ctx, {99, 16}, nullptr);
    check(block && unrelated && keel_alloc_track_snapshot(&summary, nullptr, 0) == 0 &&
              summary.live_count == 2 && summary.enabled_mask == KEEL_ALLOC_TRACK_HEAP,
          "track only resources in the selected category");
    td.live_objects = 2;
    td.open_handles = 3;
    td.active_tasks = 4;
    keel_task_scope_t scope;
    keel_task_scope_init(&scope, &td.domain, 0, 0, 32);
    check(keel_task_budget_charge(&scope, 9) && keel_manual_clock_schedule(&td.clock, 1, nullptr, nullptr),
          "leave resources pending in the audit");
    check(alloc.try_resize(alloc.ctx, block, 48, 16, 32), "shrink an attributed allocation in place");
    auto original = std::array<keel_alloc_track_entry_t, 2>{};
    check(keel_alloc_track_snapshot(nullptr, original.data(), original.size()) == original.size(),
          "snapshot both allocation identities");
    entry = original[original[0].bytes == 32 ? 0 : 1];
    check(entry.resource_id == reinterpret_cast<uintptr_t>(block) && entry.generation && entry.create_site_pcs[0],
          "heap entry has a generation and at least one return PC");
    block = alloc.realloc(alloc.ctx, block, 32, 16, 256, nullptr);
    check(block, "grow an attributed allocation");
    auto grown = std::array<keel_alloc_track_entry_t, 2>{};
    keel_alloc_track_snapshot(nullptr, grown.data(), grown.size());
    const auto& resized = grown[grown[0].bytes == 256 ? 0 : 1];
    check(resized.resource_id == reinterpret_cast<uintptr_t>(block) && resized.generation == entry.generation &&
              resized.create_site_pcs[0] == entry.create_site_pcs[0], "realloc preserves creation provenance");

    json = allocation_audit_json(td);
    check(json.contains("\"schema_version\":1") && json.contains("\"build_id\":") && json.contains("\"coverage\":") &&
              json.contains("\"clean\":false,\"metrics\":{\"live_objects\":2,\"open_handles\":3,\"active_tasks\":4,"
                            "\"scheduled_tasks\":0,\"live_stacks\":0,\"live_allocations\":1,"
                            "\"allocated_bytes\":256,\"budget_bytes\":9,\"pending_timers\":1}") &&
              json.contains("\"resource_id\":") && json.contains("\"generation\":") &&
              json.contains("\"category\":\"heap\",\"bytes\":256") && json.contains("\"create_site_pcs\":[\"0x") &&
              !json.contains("\"bytes\":99"), "audit attributes live sites to the correct domain and reports all nine metrics");
    std::array<char, 12> short_json{};
    check(keel_test_domain_audit_json(&td, short_json.data(), short_json.size()) == json.size() &&
              short_json.back() == '\0', "short JSON buffer reports the required length");

    check(keel_alloc_track_enable("all"), "enable every category");
    keel_alloc_track_record(17, 3, KEEL_ALLOC_TRACK_ISLAND, 65536, 9);
    keel_alloc_track_record(17, 4, KEEL_ALLOC_TRACK_PIN, 8, 11);
    keel_alloc_track_release(17, 2);
    keel_alloc_track_transfer(17, 3, 23);
    keel_alloc_track_transfer(17, 2, 24);
    keel_alloc_track_disable();
    keel_alloc_track_record(18, 1, KEEL_ALLOC_TRACK_ISLAND, 65536, 9);
    std::array<keel_alloc_track_entry_t, 4> sites{};
    check(keel_alloc_track_snapshot(&summary, sites.data(), sites.size()) == 4 &&
              summary.transferred_count == 1 && !summary.enabled_mask, "count adoption separately from unchanged owners");
    for (const auto& site : sites) {
        if (site.resource_id != 17) continue;
        check(site.generation == 3 ? site.owner_task == 23 && site.create_owner_task == 9
                                   : site.generation == 4 && site.owner_task == 11,
              "adoption updates only the specified generation");
    }
    keel_alloc_track_release(17, 3);
    keel_alloc_track_release(17, 4);
    alloc.free(alloc.ctx, block, 256, 16);
    other_alloc.free(other_alloc.ctx, unrelated, 99, 16);
    keel_alloc_track_snapshot(&summary, nullptr, 0);
    check(!summary.live_count && !summary.transferred_count, "release adopted and heap resources after disable");
    td.live_objects = td.open_handles = td.active_tasks = 0;
    check(keel_task_budget_release(&scope, 9) && keel_manual_clock_advance(&td.clock, 1) == 1,
          "release remaining TestDomain resources");
    check(allocation_audit_json(td).contains("\"clean\":true"), "released resources produce a clean audit");

    check(keel_alloc_track_enable("chunk"), "select chunk category for the saturation test");
    for (uint64_t i = 0; i < KEEL_ALLOC_TRACK_CAP; ++i) keel_alloc_track_record(i, 2, KEEL_ALLOC_TRACK_CHUNK, 1, 0);
    keel_alloc_track_record(0, 2, KEEL_ALLOC_TRACK_CHUNK, 1, 0);
    keel_alloc_track_record(KEEL_ALLOC_TRACK_CAP, 2, KEEL_ALLOC_TRACK_CHUNK, 1, 0);
    keel_alloc_track_snapshot(&summary, nullptr, 0);
    check(summary.live_count == KEEL_ALLOC_TRACK_CAP && summary.unattributed_count == 1,
          "only novel resources saturate the table");
    check(allocation_audit_json(td).contains("\"dropped\":1") &&
              allocation_audit_json(td).contains("\"unattributed_count\":1"), "report dropped attribution in JSON");
    keel_alloc_track_release(0, 2);
    keel_alloc_track_record(KEEL_ALLOC_TRACK_CAP, 2, KEEL_ALLOC_TRACK_CHUNK, 1, 0);
    for (uint64_t i = 1; i <= KEEL_ALLOC_TRACK_CAP; ++i) keel_alloc_track_release(i, 2);
    keel_alloc_track_snapshot(&summary, nullptr, 0);
    check(!summary.live_count && summary.unattributed_count == 1, "recycle a full table without breaking probe chains");
    keel_alloc_track_reset();
    keel_alloc_track_snapshot(&summary, nullptr, 0);
    check(!summary.unattributed_count && summary.enabled_mask == KEEL_ALLOC_TRACK_CHUNK, "reset clears capture data");
    keel_alloc_track_disable();
    keel_domain_shutdown(&td.domain);
    keel_domain_shutdown(&other.domain);
}

struct SimReplay {
    uint64_t hash;
    std::vector<std::pair<int64_t, int64_t>> deliveries;
    uint64_t drops;
};

static SimReplay run_sim_replay(uint64_t seed, uint8_t committed_byte) {
    auto storage = std::make_unique<keel_sim_storage_t>();
    keel_sim_storage_init(storage.get());
    keel_sim_universe_t universe;
    keel_sim_universe_init(&universe, seed, 50);
    auto sender = keel_sim_spawn_node(&universe, nullptr).node_id;
    auto disk_node = keel_sim_spawn_node(&universe, storage.get()).node_id;
    auto peer = keel_sim_spawn_node(&universe, nullptr).node_id;

    SimReplay replay{};
    struct DeliveryContext {
        SimReplay& replay;
        const keel_sim_universe_t& universe;
    } context{replay, universe};
    auto deliver = [](uint32_t, uint32_t, int64_t payload, void* arg) {
        auto& ctx = *static_cast<DeliveryContext*>(arg);
        ctx.replay.deliveries.emplace_back(payload, ctx.universe.now_ns);
    };
    auto send = [&](uint32_t src, uint32_t dst, int64_t delay, int64_t jitter, int64_t payload) {
        check(keel_sim_net_send(&universe, src, dst, delay, jitter, payload, deliver, &context),
              "queue simulated packet");
    };
    check(!keel_sim_net_send(&universe, UINT32_MAX, sender, 0, 0, 0, nullptr, nullptr),
          "invalid endpoints are rejected");
    keel_sim_net_partition(&universe, sender, disk_node, true);
    check(keel_sim_net_set_drop_rate(&universe, sender, peer, 1'000'000),
          "configure a deterministic drop link");
    send(sender, disk_node, 1, 0, -100);
    send(disk_node, sender, 3, 0, 12);
    send(disk_node, sender, 3, 0, 13);
    send(sender, peer, 4, 0, -200);
    send(peer, sender, 10, 20, 20);
    check(keel_sim_run_until_idle(&universe) == 3 && universe.dropped_count == 2 &&
              replay.deliveries[0] == std::pair<int64_t, int64_t>{12, 3} &&
              replay.deliveries[1] == std::pair<int64_t, int64_t>{13, 3} &&
              replay.deliveries[2].first == 20 && replay.deliveries[2].second >= 10 &&
              replay.deliveries[2].second < 30, "asymmetric partition, drop rate, jitter, and equal-deadline FIFO");
    keel_sim_net_partition(&universe, sender, disk_node, false);

    std::array<uint8_t, KEEL_SIM_PAGE_SIZE> committed{}, dirty{}, observed{}, zero{};
    committed.fill(committed_byte);
    dirty.fill(0xb7);
    int log = keel_sim_storage_create(storage.get(), "wal");
    check(log >= 0 && keel_sim_storage_write_page(storage.get(), log, 0, committed.data()),
          "write a full committed page");
    keel_sim_storage_fsync_file(storage.get(), log);
    keel_sim_storage_fsync_dir(storage.get());
    check(keel_sim_storage_write_page(storage.get(), log, 0, dirty.data()) &&
              keel_sim_storage_write_page(storage.get(), log, 1, dirty.data()) &&
              keel_sim_storage_read_page(storage.get(), log, 0, observed.data()) && observed == dirty,
          "uncommitted writes are visible before power loss");
    int temporary = keel_sim_storage_create(storage.get(), "temp");
    check(temporary >= 0 && keel_sim_storage_write_page(storage.get(), temporary, 0, dirty.data()),
          "write an uncommitted directory entry");
    keel_sim_storage_fsync_file(storage.get(), temporary);

    send(sender, disk_node, 4, 0, -300);
    keel_sim_crash_node(&universe, disk_node);
    send(disk_node, sender, 5, 0, -400);
    check(keel_sim_reboot_node(&universe, disk_node), "reboot simulated storage node");
    check(keel_sim_storage_file_exists(storage.get(), "wal") &&
              !keel_sim_storage_file_exists(storage.get(), "temp") &&
              keel_sim_storage_read_page(storage.get(), log, 0, observed.data()) && observed == committed &&
              keel_sim_storage_read_page(storage.get(), log, 1, observed.data()) && observed == zero &&
              !keel_sim_storage_read_page(storage.get(), temporary, 0, observed.data()),
          "power loss discards dirty pages and uncommitted names, retaining all 4096 committed bytes");
    send(sender, disk_node, 2, 0, 40);
    check(keel_sim_run_until_idle(&universe) == 1 && replay.deliveries.back().first == 40 &&
              universe.dropped_count == 4, "only post-reboot traffic survives the node's new incarnation");

    check(keel_sim_net_set_drop_rate(&universe, peer, sender, 500'000), "configure seeded packet loss");
    for (unsigned round = 0; round < 2; ++round) {
        for (unsigned i = 0; i < KEEL_SIM_MAX_EVENTS; ++i) {
            send(peer, sender, 1, 0, 1000 + i + round * KEEL_SIM_MAX_EVENTS);
        }
        check(!keel_sim_net_send(&universe, peer, sender, 1, 0, 0, nullptr, nullptr),
              "network queue reports capacity");
        auto delivered = keel_sim_run_until_idle(&universe);
        check(delivered > 0 && delivered < KEEL_SIM_MAX_EVENTS && universe.event_count == 0,
              "seeded link delivers and drops packets and reuses queue capacity");
    }
    replay.hash = keel_sim_trace_hash(&universe);
    replay.drops = universe.dropped_count;
    return replay;
}

static void test_deterministic_sim_replay() {
    auto first = run_sim_replay(2026, 0x51);
    auto second = run_sim_replay(2026, 0x51);
    check(first.hash && first.hash == second.hash && first.drops == second.drops &&
              first.deliveries == second.deliveries, "independent runs replay bit-identical trace hashes and deliveries");
    check(first.hash != run_sim_replay(2027, 0x51).hash, "trace records the seed-driven scenario");
    check(first.hash != run_sim_replay(2026, 0x52).hash, "trace records simulated storage contents");
}

struct TrapProbe {
    int handler_calls = 0;
    const char* kind = nullptr;
    const char* message = nullptr;
    int64_t holding_lock = -1;
    bool ran_after_trap = false;
};

static int64_t isolate_handler(void* ctx, const char* kind, const char* msg, int64_t holding_lock) {
    auto& probe = *static_cast<TrapProbe*>(ctx);
    ++probe.handler_calls;
    probe.kind = kind;
    probe.message = msg;
    probe.holding_lock = holding_lock;
    return KEEL_TRAP_ISOLATE_TASK;
}

static int64_t trap_boom(void* arg) {
    if (arg) static_cast<TrapProbe*>(arg)->ran_after_trap = false;
    keel_trap("boom");
    if (arg) static_cast<TrapProbe*>(arg)->ran_after_trap = true;
    return 99;
}

static int64_t return_forty_two(void*) {
    return 42;
}

struct TrapScene {
    keel_chunk_mgr_t* outer = nullptr;
    keel_chunk_mgr_t* inner = nullptr;
    const int* outer_context = nullptr;
    const int* inner_context = nullptr;
    TrapProbe probe;
};

static int64_t push_scopes_then_trap(void* arg) {
    auto& scene = *static_cast<TrapScene*>(arg);
    keel_mem_push(scene.inner);
    keel_ctx_push(context_key, scene.inner_context);
    return trap_boom(&scene.probe);
}

static void test_trap_isolation() {
    int outer_value = 1;
    int inner_value = 2;
    TrapScene scene;
    scene.outer = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    scene.inner = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    scene.outer_context = &outer_value;
    scene.inner_context = &inner_value;
    check(scene.outer && scene.inner, "create trap isolation scopes");

    keel_mem_push(scene.outer);
    keel_ctx_push(context_key, scene.outer_context);
    int64_t trapped = -1;
    const int64_t result = keel_rt_trap_try_call(push_scopes_then_trap, &scene, isolate_handler,
                                                 &scene.probe, &trapped);
    check(result == 0 && trapped == 1, "isolated trap returns zero and reports trapped");
    check(!scene.probe.ran_after_trap && scene.probe.handler_calls == 1,
          "longjmp skips the remainder of the trapping function");
    check(scene.probe.kind && std::strcmp(scene.probe.kind, "RuntimeTrap") == 0 &&
              scene.probe.message && std::strcmp(scene.probe.message, "boom") == 0 &&
              scene.probe.holding_lock == 0, "handler observes kind, message, and lock depth");
    check(std::strcmp(keel_rt_last_trap_message(), "boom") == 0, "last trap message is recorded");
    check(keel_current_frame()->mem_mgr == scene.outer && keel_mem_current() == scene.outer &&
              keel_ctx_get(context_key) == scene.outer_context,
          "unwind restores nested mem and ctx scopes to the boundary entry depth");
    keel_ctx_pop(context_key);
    keel_mem_pop();
    check(!keel_mem_has_scoped_arena() && !keel_ctx_get(context_key), "outer scopes pop normally");

    trapped = -1;
    check(keel_rt_trap_try_call(return_forty_two, nullptr, isolate_handler, &scene.probe, &trapped) == 42 &&
              trapped == 0, "a non-trapping body returns its value");
    trapped = -1;
    check(keel_rt_trap_try_call(trap_boom, nullptr, nullptr, nullptr, &trapped) == 0 && trapped == 1 &&
              std::strcmp(keel_rt_last_trap_message(), "boom") == 0,
          "the default ErrorManager isolates when no handler is installed");
    check(keel_rt_trap_try_call(trap_boom, nullptr, nullptr, nullptr, nullptr) == 0,
          "a null trapped_out is allowed");

    keel_chunk_mgr_dispose(scene.inner);
    keel_chunk_mgr_dispose(scene.outer);
}

struct NestScene {
    TrapProbe inner_probe;
    TrapProbe outer_probe;
    int64_t inner_result = -1;
    int64_t inner_trapped = -1;
};

static int64_t nested_boundary(void* arg) {
    auto& nest = *static_cast<NestScene*>(arg);
    nest.inner_result = keel_rt_trap_try_call(trap_boom, nullptr, isolate_handler, &nest.inner_probe,
                                              &nest.inner_trapped);
    return 5;
}

static int64_t nested_boundary_then_trap(void* arg) {
    check(nested_boundary(arg) == 5, "inner trap returned to its caller");
    keel_trap("outer trap");
    return 99;
}

static void test_nested_trap_isolation() {
    NestScene nest;
    int64_t trapped = -1;
    const int64_t result = keel_rt_trap_try_call(nested_boundary, &nest, isolate_handler,
                                                 &nest.outer_probe, &trapped);
    check(result == 5 && trapped == 0 && nest.inner_result == 0 && nest.inner_trapped == 1,
          "the innermost boundary catches the trap and the outer body continues");
    check(nest.inner_probe.handler_calls == 1 && nest.outer_probe.handler_calls == 0,
          "only the innermost ErrorManager is consulted");

    NestScene mixed;
    std::array<int64_t, 3> results{17, -1, 19};
    keel_trap_info_t info{};
    check(!keel_rt_isolate_call(nested_boundary_then_trap, &mixed, nullptr, nullptr, &results[1], &info) &&
              results == std::array<int64_t, 3>{17, 0, 19} &&
              info.kind == KEEL_TRAP_KIND_RUNTIME && info.message && std::strcmp(info.message, "outer trap") == 0 &&
              mixed.inner_result == 0 && mixed.inner_trapped == 1 && mixed.inner_probe.handler_calls == 1,
          "nested trap recovery preserves caller outputs across both isolation APIs");
}

static void test_err_mgr_scope() {
    TrapProbe pushed;
    TrapProbe boundary;
    keel_err_mgr_push(isolate_handler, &pushed);
    int64_t trapped = -1;
    check(keel_rt_trap_try_call(trap_boom, nullptr, isolate_handler, &boundary, &trapped) == 0 &&
              trapped == 1 && pushed.handler_calls == 1 && boundary.handler_calls == 0,
          "with (err:) handler takes precedence over the try_call handler");
    keel_err_mgr_pop();

    trapped = -1;
    check(keel_rt_trap_try_call(trap_boom, nullptr, isolate_handler, &boundary, &trapped) == 0 &&
              trapped == 1 && pushed.handler_calls == 1 && boundary.handler_calls == 1,
          "pop restores the boundary handler");
}

static std::atomic<int> g_nested_err_inner_calls{0};

static int64_t inner_depth_handler(void*, const char*, const char*, int64_t) {
    g_nested_err_inner_calls.fetch_add(1);
    return KEEL_TRAP_ISOLATE_TASK;
}

static int64_t nested_err_depth_body(void*) {
    keel_err_mgr_push(inner_depth_handler, nullptr);
    return trap_boom(nullptr);
}

static void test_nested_err_depth_restore() {
    g_nested_err_inner_calls.store(0);
    TrapProbe outer_probe;
    TrapProbe boundary_probe;
    keel_err_mgr_push(isolate_handler, &outer_probe);

    int64_t trapped = -1;
    check(keel_rt_trap_try_call(nested_err_depth_body, nullptr, isolate_handler, &boundary_probe,
                                &trapped) == 0 &&
              trapped == 1 && g_nested_err_inner_calls.load() == 1 &&
              outer_probe.handler_calls == 0 && boundary_probe.handler_calls == 0,
          "an isolated body may push and unwind a nested ErrorManager");

    trapped = -1;
    check(keel_rt_trap_try_call(trap_boom, nullptr, isolate_handler, &boundary_probe, &trapped) == 0 &&
              trapped == 1 && g_nested_err_inner_calls.load() == 1 &&
              outer_probe.handler_calls == 1,
          "unwinding restores err_depth and never reuses the abandoned nested handler");
    keel_err_mgr_pop();
}

#if !defined(_WIN32)
static int lock_probe_fd = -1;

static int64_t lock_probe_handler(void* ctx, const char*, const char*, int64_t holding_lock) {
    auto& probe = *static_cast<TrapProbe*>(ctx);
    ++probe.handler_calls;
    probe.holding_lock = holding_lock;
    const char byte = holding_lock ? 'L' : 'N';
    (void)!write(lock_probe_fd, &byte, 1);
    return KEEL_TRAP_ISOLATE_TASK;
}

static void test_shared_write_lock_forces_abort() {
    int fds[2];
    check(pipe(fds) == 0, "create lock trap probe pipe");
    const pid_t pid = fork();
    check(pid >= 0, "fork lock trap child");
    if (pid == 0) {
        close(fds[0]);
        lock_probe_fd = fds[1];
        TrapProbe probe;
        keel_rt_enter_shared_write_lock();
        int64_t trapped = 0;
        keel_rt_trap_try_call(trap_boom, nullptr, lock_probe_handler, &probe, &trapped);
        _exit(0);
    }
    close(fds[1]);
    char byte = 0;
    check(read(fds[0], &byte, 1) == 1 && byte == 'L',
          "handler sees the shared write lock before the abort decision");
    close(fds[0]);
    int status = 0;
    check(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && WEXITSTATUS(status) == 101,
          "holding a shared write lock forces PoisonAndAbort (exit 101)");
}

static int64_t recursively_trapping_handler(void*, const char*, const char*, int64_t) {
    keel_trap("handler boom");
    return KEEL_TRAP_ISOLATE_TASK;
}

static void test_recursive_trap_handler_aborts() {
    const pid_t pid = fork();
    check(pid >= 0, "fork recursive trap child");
    if (pid == 0) {
        int64_t trapped = 0;
        keel_rt_trap_try_call(trap_boom, nullptr, recursively_trapping_handler, nullptr, &trapped);
        _exit(0);
    }
    int status = 0;
    check(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && WEXITSTATUS(status) == 101,
          "a trap raised by an ErrorManager handler forces PoisonAndAbort");
}
#endif

static int64_t yield_inside_isolation(void*) {
    keel_coro_yield();
    return 42;
}

static void suspend_inside_isolation_task(void* arg) {
    TrapProbe probe;
    int64_t trapped = -1;
    check(keel_rt_trap_try_call(yield_inside_isolation, nullptr, isolate_handler, &probe, &trapped) == 42 &&
              trapped == 0 && probe.handler_calls == 0,
          "the isolation body resumes and returns without a trap");
    static_cast<std::atomic<bool>*>(arg)->store(true);
}

static void run_suspend_inside_isolation() {
    std::atomic<bool> completed{false};
    keel_local_sched_t* scheduler = keel_local_sched_create(1);
    check(scheduler, "create scheduler for isolation suspension");
    check(keel_local_sched_spawn(scheduler, suspend_inside_isolation_task, &completed) == KEEL_SPAWN_OK,
          "spawn isolation suspension task");
    check(keel_local_sched_wait_idle(scheduler, keel_monotonic_now_ns() + 5'000'000'000),
          "isolation suspension scheduler reaches idle");
    keel_local_sched_destroy(scheduler);
    check(completed.load(), "isolation suspension task completes");
}

static void test_suspend_inside_isolation_succeeds() {
#if !defined(_WIN32)
    const pid_t pid = fork();
    check(pid >= 0, "fork isolation suspension child");
    if (pid == 0) {
        run_suspend_inside_isolation();
        _exit(0);
    }
    int status = 0;
    check(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0,
          "a coroutine can suspend inside an active trap isolation boundary");
#else
    run_suspend_inside_isolation();
#endif
}

struct BumpState {
    alignas(64) unsigned char storage[4096]{};
    int64_t used = 0;
    int64_t limit = 4096;
    int allocs = 0;
    int destroys = 0;
};

static void* bump_alloc(void* state, int64_t size, int64_t align) {
    auto& bump = *static_cast<BumpState*>(state);
    if (size <= 0) size = 1;
    if (align <= 0) align = 1;
    const int64_t base = (bump.used + align - 1) / align * align;
    if (base > bump.limit || size > bump.limit - base) return nullptr;
    ++bump.allocs;
    bump.used = base + size;
    return bump.storage + base;
}

static void bump_destroy(void* state) {
    ++static_cast<BumpState*>(state)->destroys;
}

static int64_t bump_used(void* state) {
    return static_cast<BumpState*>(state)->used;
}

static int64_t allocate_past_quota(void*) {
    return static_cast<int64_t>(reinterpret_cast<uintptr_t>(keel_arena_alloc(nullptr, 4096)));
}

static void test_custom_mem_manager() {
    BumpState bump;
    const int64_t handle = keel_custom_mem_mgr_create(&bump, bump_alloc, bump_destroy, bump_used);
    check(handle != 0 && (handle & 1) == 1 && keel_custom_mem_mgr_used(handle) == 0,
          "custom MemManager handle is tagged and starts empty");

    void* active = reinterpret_cast<void*>(static_cast<uintptr_t>(handle));
    keel_mem_push(active);
    check(keel_mem_current() == active && keel_mem_has_scoped_arena(),
          "custom MemManager becomes the active context.mem handle");

    auto* numbers = static_cast<int*>(keel_arena_alloc(nullptr, sizeof(int) * 4));
    *numbers = 7;
    char* text = keel_rt_alloc_cstr(8);
    std::strcpy(text, "custom");
    const char* joined = keel_str_concat("cu", "stom!");
    check(reinterpret_cast<uintptr_t>(numbers) % 16 == 0 && bump.allocs == 3 &&
              *numbers == 7 && std::strcmp(text, "custom") == 0 &&
              std::strcmp(joined, "custom!") == 0,
          "arena, cstr, and concat allocations route through the hook");
    check(keel_custom_mem_mgr_used(handle) == bump.used && keel_arena_used(active) == bump.used &&
              keel_arena_live(active) == 0,
          "custom used counters are visible through the arena ABI");

    const int64_t remaining = bump.limit - bump.used;
    check(!keel_rt_alloc_cstr(static_cast<size_t>(remaining + 1)),
          "quota exhaustion makes cstr allocation return null");
    TrapProbe probe;
    int64_t trapped = -1;
    check(keel_rt_trap_try_call(allocate_past_quota, nullptr, isolate_handler, &probe, &trapped) == 0 &&
              trapped == 1 && probe.handler_calls == 1 &&
              std::strcmp(keel_rt_last_trap_message(), "MemManager budget exceeded") == 0,
          "arena allocation past the custom quota traps inside the isolation boundary");

    keel_mem_pop();
    check(!keel_mem_has_scoped_arena() && keel_mem_current() != active,
          "popping the custom MemManager restores ambient memory");
    keel_custom_mem_mgr_destroy(handle);
    check(bump.destroys == 1 && keel_custom_mem_mgr_used(handle) == -1,
          "destroy invokes the hook once and invalidates the handle");
    keel_custom_mem_mgr_destroy(handle);
    check(bump.destroys == 1, "destroying an invalid handle is a no-op");

    BumpState routed;
    const int64_t arena_handle = keel_custom_mem_mgr_create(&routed, bump_alloc, bump_destroy, bump_used);
    keel_arena_destroy(reinterpret_cast<void*>(static_cast<uintptr_t>(arena_handle)));
    check(arena_handle != 0 && routed.destroys == 1 && keel_custom_mem_mgr_used(arena_handle) == -1,
          "keel_arena_destroy routes tagged handles through the destroy hook");
}

static void test_custom_mem_collection_routing() {
    BumpState bump;
    const int64_t handle = keel_custom_mem_mgr_create(&bump, bump_alloc, bump_destroy, bump_used);
    check(handle != 0, "create custom MemManager for collection routing");
    void* active = reinterpret_cast<void*>(static_cast<uintptr_t>(handle));
    keel_mem_push(active);

    const int allocs_before = bump.allocs;
    int64_t bytes = keel_bytes_create(32);
    check(bytes != 0 && bump.allocs > allocs_before && keel_bytes_is_arena_backed(bytes) == 1,
          "Bytes routes its header and storage through the custom allocator");
    check(keel_bytes_append_str(bytes, "custom bytes") == 1 &&
              keel_bytes_len(bytes) == 12 &&
              std::memcmp(keel_bytes_data(bytes), "custom bytes", 12) == 0,
          "Bytes grows and writes through custom-manager-backed storage");
    const char* bytes_text = keel_bytes_to_str(bytes);
    check(bytes_text && std::strcmp(bytes_text, "custom bytes") == 0,
          "Bytes text conversion stays on the custom manager");

    int64_t typed = keel_typed_buf_create(64, 64, 2);
    check(typed != 0 && keel_typed_buf_is_arena_backed(typed) == 1 &&
              keel_typed_buf_data(typed) % 64 == 0,
          "TypedBuffer honors alignment through the custom allocator");
    auto* values = reinterpret_cast<int64_t*>(static_cast<uintptr_t>(keel_typed_buf_data(typed)));
    values[0] = 11;
    values[1] = 22;
    keel_typed_buf_set_len(typed, 2);
    check(keel_typed_buf_reserve(typed, 8) == 1 &&
              reinterpret_cast<int64_t*>(static_cast<uintptr_t>(keel_typed_buf_data(typed)))[0] == 11 &&
              reinterpret_cast<int64_t*>(static_cast<uintptr_t>(keel_typed_buf_data(typed)))[1] == 22,
          "TypedBuffer growth preserves contents and remains custom-backed");

    int64_t buf = keel_buf_new();
    check(buf != 0, "StringBuilder starts on the custom manager");
    keel_buf_push_str(buf, "scoped");
    keel_buf_push_i64(buf, 42);
    check(std::strcmp(keel_buf_as_str(buf), "scoped42") == 0,
          "StringBuilder reads back custom-manager-backed bytes");

    keel_buf_free(buf);
    keel_typed_buf_destroy(typed);
    keel_bytes_destroy(bytes);
    check(bump.destroys == 0, "destroying arena-backed collection handles never frees through the heap");
    keel_mem_pop();
    keel_custom_mem_mgr_destroy(handle);
    check(keel_custom_mem_mgr_used(handle) == -1, "collection routing scope tears down cleanly");
}

static void test_custom_mem_descriptor_reuse() {
    BumpState bump;
    const size_t baseline = keel_custom_mem_mgr_live_count();
    for (unsigned iteration = 0; iteration < 20'000; ++iteration) {
        const int64_t handle = keel_custom_mem_mgr_create(&bump, bump_alloc, bump_destroy, bump_used);
        check(handle != 0 && keel_custom_mem_mgr_live_count() == baseline + 1,
              "each scope owns exactly one live descriptor");
        keel_custom_mem_mgr_destroy(handle);
        check(keel_custom_mem_mgr_live_count() == baseline,
              "normal scope exit returns the descriptor slot");
    }

    std::vector<int64_t> handles;
    handles.reserve(64);
    for (unsigned i = 0; i < 64; ++i) {
        handles.push_back(keel_custom_mem_mgr_create(&bump, bump_alloc, bump_destroy, bump_used));
        check(handles.back() != 0, "slot table serves concurrent custom managers");
    }
    check(keel_custom_mem_mgr_live_count() == baseline + handles.size(),
          "live descriptor accounting tracks nested custom managers");
    for (int64_t handle : handles) keel_custom_mem_mgr_destroy(handle);
    check(keel_custom_mem_mgr_live_count() == baseline,
          "destroying all nested custom managers restores the baseline");
}

static void check_island_trap(keel_isolated_fn fn, void* arg, const char* message) {
    int64_t trapped = 0;
    keel_rt_trap_try_call(fn, arg, nullptr, nullptr, &trapped);
    check(trapped == 1 && std::strcmp(keel_rt_last_trap_message(), message) == 0, message);
}

static void test_modal_islands() {
    static_assert(sizeof(keel_chunk_hdr_t) <= 64);
    keel_mem_set_sanitize(true);
    auto* parent = keel_island_create(8 * KEEL_CHUNK_SIZE);
    auto* child = keel_island_create(4 * KEEL_CHUNK_SIZE);
    auto* source = keel_island_create(4 * KEEL_CHUNK_SIZE);
    check(parent && child && source, "allocate modal islands");

    struct RootUpdate { keel_island_t* island; void* root; } foreign{
        source, keel_chunk_mgr_alloc(child->chunk_mgr, sizeof(int)).ptr,
    };
    check_island_trap([](void* arg) -> int64_t {
        const auto* update = static_cast<const RootUpdate*>(arg);
        keel_island_set_root(update->island, update->root);
        return 0;
    }, &foreign, "island root must belong to its island");

    keel_island_pin_mut(source, 17);
    keel_island_pin_mut(source, 17);
    auto root = keel_chunk_mgr_alloc(source->chunk_mgr, 60 * 1024);
    auto later = keel_chunk_mgr_alloc(source->chunk_mgr, 60 * 1024);
    auto* source_root = static_cast<unsigned char*>(root.ptr);
    auto* source_later = static_cast<unsigned char*>(later.ptr);
    *source_root = 11;
    *source_later = 12;
    keel_island_set_root(source, source_root);
    check(keel_island_is_pinned(source) && source->pin_depth == 2, "same fiber can pin twice");
    check_island_trap([](void* arg) -> int64_t {
        keel_island_pin_mut(static_cast<keel_island_t*>(arg), 18);
        return 0;
    }, source, "mutable island is pinned by another fiber");
    check_island_trap([](void* arg) -> int64_t {
        keel_island_unpin_mut(static_cast<keel_island_t*>(arg), 18);
        return 0;
    }, source, "invalid mutable island unpin");
    check_island_trap([](void* arg) -> int64_t {
        keel_island_freeze(static_cast<keel_island_t*>(arg));
        return 0;
    }, source, "operation requires an unpinned island");
    check_island_trap([](void* arg) -> int64_t {
        keel_island_destroy(static_cast<keel_island_t*>(arg));
        return 0;
    }, source, "operation requires an unpinned island");
    keel_island_unpin_mut(source, 17);
    std::thread resumed([&] { keel_island_unpin_mut(source, 17); });
    resumed.join();

    check(keel_island_freeze(source) == source && keel_island_is_frozen(source) &&
              source->island_refs.load() == 1 && keel_island_get_root(source) == root.ptr,
          "freeze transfers the mutable owner to one frozen reference");
    check((keel_chunk_flags(keel_chunk_from_ptr(root.ptr)) & KEEL_CHUNK_FROZEN) &&
              (keel_chunk_flags(keel_chunk_from_ptr(later.ptr)) & KEEL_CHUNK_FROZEN) &&
              !keel_chunk_mgr_alloc(source->chunk_mgr, 16).ptr &&
              !keel_borrow_write_begin(root.ptr), "freeze covers all existing chunks and blocks writes");
    check(keel_island_import_frozen(parent, source) == root.ptr &&
              keel_island_import_frozen(parent, source) == root.ptr &&
              source->island_refs.load() == 2 && parent->import_count == 1,
          "repeated imports retain once per destination");
    keel_island_import_frozen(child, source);

    auto* shared = keel_island_create(KEEL_CHUNK_SIZE);
    keel_island_import_frozen(shared, source);
    keel_island_freeze(shared);
    keel_island_import_frozen(child, shared);
    keel_island_release_frozen(shared);
    check(source->island_refs.load() == 4, "imports retain a shared DAG leaf through every parent");

    auto child_root = keel_chunk_mgr_alloc(child->chunk_mgr, 60 * 1024);
    auto child_large = keel_chunk_mgr_alloc(child->chunk_mgr, 72 * 1024);
    keel_island_set_root(child, child_root.ptr);
    const auto parent_id = keel_island_mgr_id(parent);
    const auto parent_used = keel_chunk_mgr_stats(parent->chunk_mgr).used_bytes;
    const auto child_used = keel_chunk_mgr_stats(child->chunk_mgr).used_bytes;
    keel_island_pin_mut(child, 22);
    struct Adoption { keel_island_t* parent; keel_island_t* child; } adoption{parent, child};
    check_island_trap([](void* arg) -> int64_t {
        const auto* state = static_cast<const Adoption*>(arg);
        keel_island_adopt(state->parent, state->child);
        return 0;
    }, &adoption, "operation requires an unpinned island");
    keel_island_unpin_mut(child, 22);
    check(keel_island_adopt(parent, child) == child_root.ptr &&
              keel_chunk_from_ptr(child_root.ptr)->mgr_id == parent_id &&
              keel_chunk_from_ptr(child_large.ptr)->mgr_id == parent_id &&
              keel_chunk_validate(child_root) && keel_chunk_validate(child_large) &&
              keel_chunk_mgr_stats(parent->chunk_mgr).used_bytes == parent_used + child_used &&
              parent->import_count == 2 && source->island_refs.load() == 3,
          "adopt joins regular and oversized chunks, budgets and deduplicated imports");

    std::thread reader([handle = keel_island_retain_frozen(source)] {
        auto* value = static_cast<const unsigned char*>(keel_island_get_root(handle));
        check(*value == 11, "concurrent frozen owner can read the root");
        keel_island_release_frozen(handle);
    });
    reader.join();
    keel_island_release_frozen(source);
    check(*source_root == 11 && *source_later == 12, "import keeps frozen allocations alive");
    keel_island_destroy(parent);
    check(!keel_chunk_validate(root) && !keel_chunk_validate(child_large) &&
              *source_root == KEEL_MEM_POISON_BYTE && *source_later == KEEL_MEM_POISON_BYTE,
          "destruction invalidates adopted chunks and poisons the released DAG leaf");
    keel_chunk_pool_reclaim_idle();

    auto* pool = keel_pool_mgr_create(sizeof(int));
    auto slot = keel_pool_mgr_alloc_raw(pool);
    *static_cast<unsigned char*>(slot.ptr) = 7;
    check(keel_pool_mgr_free_raw(pool, slot) && *static_cast<unsigned char*>(slot.ptr) == KEEL_MEM_POISON_BYTE,
          "debug sanitization poisons recycled slots");
    keel_pool_mgr_destroy(pool);
    keel_mem_set_sanitize(false);
}

static void test_modal_island_retirement() {
    for (bool sanitize : {false, true}) {
        keel_mem_set_sanitize(sanitize);
        keel_chunk_pool_reclaim_idle();
        const auto before = keel_global_chunk_pool_stats();
        const size_t before_large = keel_global_chunk_pool_large_count();
        std::array<keel_island_t*, 256> islands{};
        for (auto*& island : islands) {
            island = keel_island_create(4 * KEEL_CHUNK_SIZE);
            check(island && keel_chunk_mgr_alloc(island->chunk_mgr, 64).ptr &&
                      keel_chunk_mgr_alloc(island->chunk_mgr, 70000).ptr &&
                      keel_chunk_mgr_alloc(island->chunk_mgr, 70000).ptr,
                  "allocate both regular and oversized chunks in each modal island");
        }
        check(keel_global_chunk_pool_large_count() == before_large + 2 * islands.size(),
              "large allocations are tracked while their islands are live");
        for (auto* island : islands) keel_island_destroy(island);
        check(keel_chunk_pool_cached_count() <= KEEL_CHUNK_POOL_CAP,
              "destroyed modal islands respect the chunk cache cap");
        check(keel_global_chunk_pool_large_count() == before_large &&
                  keel_global_chunk_pool_stats().checked_out == before.checked_out,
              "destroying modal islands immediately releases oversized chunks");
    }
    keel_mem_set_sanitize(false);
    keel_chunk_pool_reclaim_idle();
}

struct GcNode {
    GcNode* next;
    uint64_t value;
};

static constexpr uint32_t gc_node_edges[] = {offsetof(GcNode, next)};
static constexpr keel_type_trace_info_t gc_node_trace = {
    "GcNode", sizeof(GcNode), alignof(GcNode), 1, gc_node_edges, 0,
};

static GcNode* alloc_gc_node(keel_local_gc_t* gc) {
    auto* node = static_cast<GcNode*>(keel_local_gc_alloc(gc, &gc_node_trace));
    check(node && !node->next && !node->value, "GC allocates zeroed nodes");
    check(keel_chunk_from_ptr(node)->mgr_id == keel_local_gc_mgr_id(gc),
          "the node's chunk belongs to its manager");
    return node;
}

static void test_local_gc_cycles_and_poisoning() {
    constexpr unsigned cycles = 10'000;
    const auto before = keel_global_chunk_pool_stats().checked_out;
    auto* gc = keel_local_gc_create(KEEL_CHUNK_SIZE);
    check(gc, "create a local GC manager");
    auto* a = alloc_gc_node(gc);
    auto* b = alloc_gc_node(gc);
    a->next = b;
    b->next = a;
    a->value = 17;
    b->value = 23;
    keel_local_gc_set_root(gc, a, &gc_node_trace);
    keel_mem_set_sanitize(true);

    auto* c = alloc_gc_node(gc);
    auto* d = alloc_gc_node(gc);
    check(keel_chunk_from_ptr(a) == keel_chunk_from_ptr(d), "live and dead cycles share a chunk");
    const auto warmed = keel_global_chunk_pool_stats();
#if defined(__APPLE__) || defined(__linux__)
    const auto warmed_rss = resident_bytes();
#endif
    for (unsigned i = 0; i < cycles; ++i) {
        c->next = d;
        d->next = c;
        keel_local_gc_collect(gc);
        check(keel_local_gc_get_root(gc) == a && a->next == b && b->next == a &&
                  a->value == 17 && b->value == 23,
              "reachable cycle stays at the same addresses");
        if (i == 0) {
            const auto* retired = reinterpret_cast<const unsigned char*>(c);
            for (size_t byte = 0; byte < sizeof(GcNode); ++byte) {
                check(retired[byte] == KEEL_MEM_POISON_BYTE, "sweep poisons the entire payload");
            }
        }
        if (i + 1 < cycles) {
            auto* first = alloc_gc_node(gc);
            auto* second = alloc_gc_node(gc);
            check((first == c && second == d) || (first == d && second == c),
                  "the dead cycle's slots are reused within the chunk");
            c = first;
            d = second;
        }
    }
    auto stats = keel_local_gc_stats(gc);
    const auto after = keel_global_chunk_pool_stats();
    check(stats.live_objects == 2 && stats.live_bytes == 2 * sizeof(GcNode) &&
              stats.total_collections == cycles && stats.total_reclaimed_objects == 2 * cycles &&
              stats.total_reclaimed_bytes == 2 * cycles * sizeof(GcNode) && stats.empty_chunks_returned == 0,
          "GC stats account for every reclaimed cycle");
    check(after.checked_out == before + 1 && after.total_allocated == warmed.total_allocated,
          "10,000 collections require no additional chunks");
#if defined(__APPLE__) || defined(__linux__)
    check(resident_bytes() <= warmed_rss + 2 * 1024 * 1024, "10,000 collections keep flat RSS");
#endif
    keel_local_gc_set_root(gc, nullptr, nullptr);
    keel_local_gc_collect(gc);
    stats = keel_local_gc_stats(gc);
    check(stats.live_objects == 0 && stats.empty_chunks_returned == 1 &&
              keel_global_chunk_pool_stats().checked_out == before,
          "clearing the sole root returns the empty chunk to the pool");
    check(alloc_gc_node(gc), "allocate again after returning an empty chunk");
    keel_local_gc_destroy(gc);
    keel_mem_set_sanitize(false);
    check(keel_global_chunk_pool_stats().checked_out == before, "destroy returns remaining chunks");
}

static void test_local_gc_deep_graph() {
    constexpr unsigned nodes = 50'000;
    const auto before = keel_global_chunk_pool_stats().checked_out;
    auto* gc = keel_local_gc_create(2 * nodes * sizeof(GcNode));
    check(gc, "create a local GC for a deep graph");
    GcNode* head = nullptr;
    for (unsigned i = 1; i <= nodes; ++i) {
        auto* node = alloc_gc_node(gc);
        node->next = head;
        node->value = i;
        head = node;
    }
    keel_local_gc_set_root(gc, head, &gc_node_trace);
    keel_local_gc_collect(gc);
    auto stats = keel_local_gc_stats(gc);
    check(stats.live_objects == nodes && stats.total_reclaimed_objects == 0 &&
              keel_local_gc_get_root(gc) == head, "iterative mark reaches all 50,000 nodes");
    for (unsigned i = nodes; i != 0; --i) {
        check(head && head->value == i, "each node remains in the deep list");
        head = head->next;
    }
    check(!head, "deep list retains its null tail");
    const auto leased = keel_global_chunk_pool_stats().checked_out - before;
    keel_local_gc_set_root(gc, nullptr, nullptr);
    keel_local_gc_collect(gc);
    stats = keel_local_gc_stats(gc);
    check(stats.live_objects == 0 && stats.total_reclaimed_objects == nodes &&
              leased > 1 && stats.empty_chunks_returned == leased,
          "sweep reclaims every node and returns every empty chunk");
    keel_local_gc_destroy(gc);
    check(keel_global_chunk_pool_stats().checked_out == before, "deep graph returns all leases");
}

static void test_local_gc_exact_island_edges() {
    struct Edges {
        const void* foreign_mut;
        const void* foreign_frozen;
        const void* boundary_frozen;
        const void* large_interior;
        const void* stack;
        const void* heap;
        const void* guarded;
        const void* interior;
        const void* declared_frozen;
    };
    static constexpr uint32_t offsets[] = {
        offsetof(Edges, foreign_mut), offsetof(Edges, foreign_frozen),
        offsetof(Edges, boundary_frozen), offsetof(Edges, large_interior),
        offsetof(Edges, stack), offsetof(Edges, heap), offsetof(Edges, guarded),
        offsetof(Edges, interior),
    };
    static constexpr keel_type_trace_info_t trace = {
        "Edges", sizeof(Edges), alignof(Edges), std::size(offsets), offsets, 1,
    };
    const auto before = keel_global_chunk_pool_stats().checked_out;
    auto* gc = keel_local_gc_create(KEEL_CHUNK_SIZE);
    auto* foreign = keel_local_gc_create(KEEL_CHUNK_SIZE);
    auto* source = keel_island_create(4 * KEEL_CHUNK_SIZE);
    auto* leaf = keel_island_create(KEEL_CHUNK_SIZE);
    check(gc && foreign && source && leaf, "allocate GC managers and frozen DAG");
    auto* frozen = static_cast<uint64_t*>(keel_chunk_mgr_alloc(source->chunk_mgr, sizeof(uint64_t)).ptr);
    constexpr size_t aligned_size = 256;
    auto* boundary = static_cast<uint64_t*>(keel_chunk_mgr_alloc_aligned(source->chunk_mgr, aligned_size,
                                                                       KEEL_CHUNK_SIZE));
    check(frozen && boundary && reinterpret_cast<uintptr_t>(boundary) % KEEL_CHUNK_SIZE == 0,
          "allocate frozen objects including one at an interior chunk boundary");
    std::memset(boundary, 0, aligned_size);
    *boundary = keel_local_gc_mgr_id(gc);
    constexpr size_t large_size = 70000;
    auto* large = static_cast<unsigned char*>(keel_chunk_mgr_alloc(source->chunk_mgr, large_size).ptr);
    check(large, "allocate a frozen object larger than a chunk");
    const auto manager_id = keel_local_gc_mgr_id(gc);
    const auto* large_base = reinterpret_cast<unsigned char*>(keel_chunk_from_ptr(large));
    const size_t interior_boundary = static_cast<size_t>(large_base + KEEL_CHUNK_SIZE - large);
    std::vector<unsigned char> expected(large_size, 0);
    std::memcpy(expected.data() + interior_boundary, &manager_id, sizeof(manager_id));
    std::memcpy(large, expected.data(), expected.size());
    *frozen = 42;
    keel_island_set_root(source, frozen);
    keel_island_freeze(leaf);
    keel_island_import_frozen(source, leaf);
    keel_island_freeze(source);
    check(keel_local_gc_import_frozen(gc, source) == frozen &&
              keel_local_gc_import_frozen(gc, source) == frozen && source->island_refs.load() == 2,
          "GC imports retain each frozen island once");
    keel_island_release_frozen(source);

    auto* root = static_cast<Edges*>(keel_local_gc_alloc(gc, &trace));
    check(root, "allocate a GC root with exact edges");
    keel_local_gc_set_root(gc, root, &trace);
    auto* foreign_node = alloc_gc_node(foreign);
    keel_local_gc_set_root(foreign, foreign_node, &gc_node_trace);
    foreign_node->value = 21;
    foreign_node->next = alloc_gc_node(gc);
    uint64_t stack_value = 123;
    auto* heap_value = static_cast<uint64_t*>(std::malloc(sizeof(uint64_t)));
    check(heap_value, "allocate a foreign heap object");
    *heap_value = 456;
    constexpr size_t mapping_size = 2 * KEEL_CHUNK_SIZE;
#if defined(_WIN32)
    void* mapping = VirtualAlloc(nullptr, mapping_size, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    SYSTEM_INFO system_info;
    GetSystemInfo(&system_info);
    const size_t page_size = system_info.dwPageSize;
    check(mapping, "allocate guarded test mapping");
#else
    void* mapping = mmap(nullptr, mapping_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    const long page_size = sysconf(_SC_PAGESIZE);
    check(mapping != MAP_FAILED && page_size > 0, "allocate guarded test mapping");
#endif
    const auto aligned = (reinterpret_cast<uintptr_t>(mapping) + KEEL_CHUNK_SIZE - 1) & KEEL_CHUNK_MASK;
    auto* guard = reinterpret_cast<unsigned char*>(aligned);
#if defined(_WIN32)
    DWORD old_protection;
    check(VirtualProtect(guard, page_size, PAGE_NOACCESS, &old_protection), "protect masked chunk base");
#else
    check(mprotect(guard, static_cast<size_t>(page_size), PROT_NONE) == 0, "protect masked chunk base");
#endif
    root->foreign_mut = foreign_node;
    root->foreign_frozen = frozen;
    root->boundary_frozen = boundary;
    root->large_interior = large + interior_boundary + 256;
    root->stack = &stack_value;
    root->heap = heap_value;
    root->guarded = guard + KEEL_CHUNK_SIZE - 128;
    root->interior = reinterpret_cast<unsigned char*>(alloc_gc_node(gc)) + 1;
    // Use a local address here to distinguish descriptor skipping from the ID filter.
    root->declared_frozen = alloc_gc_node(gc);
    keel_local_gc_collect(gc);
    const auto stats = keel_local_gc_stats(gc);
    check(stats.live_objects == 1 && stats.total_reclaimed_objects == 3 &&
              keel_local_gc_stats(foreign).live_objects == 1 && foreign_node->value == 21 &&
              *frozen == 42 && *boundary == keel_local_gc_mgr_id(gc) && leaf->island_refs.load() == 2,
          "mark follows exact local slots and preserves foreign and frozen islands");
    check(stack_value == 123 && *heap_value == 456 &&
              std::memcmp(large, expected.data(), expected.size()) == 0,
          "mark leaves foreign stack, heap and oversized island storage intact");
    keel_local_gc_destroy(gc);
    check(leaf->island_refs.load() == 1, "destroy releases frozen imports through the DAG");
    keel_local_gc_destroy(foreign);
    keel_island_release_frozen(leaf);
    std::free(heap_value);
#if defined(_WIN32)
    check(VirtualFree(mapping, 0, MEM_RELEASE), "release guarded test mapping");
#else
    check(munmap(mapping, mapping_size) == 0, "release guarded test mapping");
#endif
    check(keel_global_chunk_pool_stats().checked_out == before, "destroy returns all imported chunks");
}

static void test_local_gc_quiescence() {
    auto* gc = keel_local_gc_create(4 * sizeof(GcNode));
    check(gc, "create a GC manager with a small allocation budget");
    keel_local_gc_pin_mut(gc, 17);
    keel_local_gc_pin_mut(gc, 17);
    auto* root = alloc_gc_node(gc);
    keel_local_gc_set_root(gc, root, &gc_node_trace);
    for (unsigned i = 0; i < 3; ++i) alloc_gc_node(gc);
    check(!keel_local_gc_alloc(gc, &gc_node_trace), "allocation enforces the live-byte budget");
    keel_local_gc_maybe_collect(gc);
    check_island_trap([](void* arg) -> int64_t {
        keel_local_gc_collect(static_cast<keel_local_gc_t*>(arg));
        return 0;
    }, gc, "operation requires an unpinned island");
    check_island_trap([](void* arg) -> int64_t {
        keel_local_gc_destroy(static_cast<keel_local_gc_t*>(arg));
        return 0;
    }, gc, "operation requires an unpinned island");
    check_island_trap([](void* arg) -> int64_t {
        keel_local_gc_pin_mut(static_cast<keel_local_gc_t*>(arg), 18);
        return 0;
    }, gc, "mutable island is pinned by another fiber");
    check_island_trap([](void* arg) -> int64_t {
        keel_local_gc_unpin_mut(static_cast<keel_local_gc_t*>(arg), 18);
        return 0;
    }, gc, "invalid mutable island unpin");
    keel_local_gc_unpin_mut(gc, 17);
    check(keel_local_gc_stats(gc).total_collections == 0 && keel_local_gc_stats(gc).live_objects == 4,
          "a nested unpin leaves the manager pinned");
    std::thread resumed([&] { keel_local_gc_unpin_mut(gc, 17); });
    resumed.join();
    keel_local_gc_maybe_collect(gc);
    const auto stats = keel_local_gc_stats(gc);
    check(stats.total_collections == 1 && stats.live_objects == 1 &&
              stats.total_reclaimed_objects == 3 && keel_local_gc_get_root(gc) == root,
          "final unpin by the same logical fiber collects above the soft threshold");
    keel_local_gc_destroy(gc);
}

static void test_local_gc_layouts() {
    static constexpr keel_type_trace_info_t large = {"Large", 48 * 1024, 4096, 0, nullptr, 0};
    static constexpr keel_type_trace_info_t aligned = {"Aligned", 16, 256, 0, nullptr, 0};
    static constexpr keel_type_trace_info_t empty = {"Empty", 0, 1, 0, nullptr, 0};
    static constexpr keel_type_trace_info_t too_big = {"TooBig", KEEL_CHUNK_SIZE, 8, 0, nullptr, 0};
    auto* gc = keel_local_gc_create(2 * KEEL_CHUNK_SIZE);
    check(gc, "create a GC manager for mixed sizes and alignments");
    void* root = keel_local_gc_alloc(gc, &large);
    void* a = keel_local_gc_alloc(gc, &aligned);
    void* b = keel_local_gc_alloc(gc, &aligned);
    void* zero = keel_local_gc_alloc(gc, &empty);
    check(root && reinterpret_cast<uintptr_t>(root) % large.align == 0 &&
              a && reinterpret_cast<uintptr_t>(a) % aligned.align == 0 &&
              b && reinterpret_cast<uintptr_t>(b) % aligned.align == 0 && a != b && zero &&
              !keel_local_gc_alloc(gc, &too_big), "GC handles alignment, zero size and the chunk size limit");
    keel_local_gc_set_root(gc, root, &large);
    check_island_trap([](void* arg) -> int64_t {
        auto* gc = static_cast<keel_local_gc_t*>(arg);
        keel_local_gc_set_root(gc, keel_local_gc_get_root(gc), &gc_node_trace);
        return 0;
    }, gc, "local GC root must be a live object with its exact trace descriptor");
    keel_local_gc_collect(gc);
    const auto stats = keel_local_gc_stats(gc);
    check(keel_local_gc_get_root(gc) == root && stats.live_bytes == large.size &&
              stats.total_reclaimed_objects == 3 && stats.total_reclaimed_bytes == 2 * aligned.size + 1 &&
              stats.empty_chunks_returned == 2, "GC keeps the large object and frees other size classes");
    keel_local_gc_destroy(gc);
}

#if !defined(_WIN32)
static void test_chunk_quarantine() {
    const pid_t child = fork();
    check(child >= 0, "could not fork quarantine test");
    if (child == 0) {
        check(setenv("KEEL_SANITIZE_QUARANTINE", "1", 1) == 0, "cannot enable chunk quarantine");
        keel_mem_set_sanitize(true);
        auto* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
        check(arena != nullptr, "could not allocate quarantined arena");
        auto* old = static_cast<volatile unsigned char*>(keel_chunk_mgr_alloc(arena, 16).ptr);
        check(old != nullptr, "could not allocate in quarantined arena");
        *old = 17;
        keel_chunk_mgr_dispose(arena);
        _exit(*old);
    }
    int status = 0;
    check(waitpid(child, &status, 0) == child && WIFSIGNALED(status) &&
          (WTERMSIG(status) == SIGSEGV || WTERMSIG(status) == SIGBUS), "retired chunk did not fault");
}
#endif

static void test_json_string_runs() {
    std::array<char, 24> text;
    const auto address = static_cast<int64_t>(reinterpret_cast<uintptr_t>(text.data()));
    for (size_t pos = 0; pos < text.size() - 1; ++pos) {
        for (int byte = 0; byte < 128; ++byte) {
            text.fill('a');
            text.back() = '"';
            text[pos] = static_cast<char>(byte);
            const auto expected = byte < 0x20 ? -2 :
                static_cast<int64_t>(byte == '"' || byte == '\\' ? pos : text.size() - 1);
            check(keel_json_scan_string_run(address, text.size(), 0) == expected,
                  "JSON scanner skipped a delimiter or control byte");
        }
    }
    text.fill('a');
    text[7] = static_cast<char>(0xc3);
    text[8] = static_cast<char>(0xa9);
    text[9] = '"';
    check(keel_json_scan_string_run(address, text.size(), 0) == 9,
          "JSON scanner accepts UTF-8 across a word boundary");
    text[8] = 'x';
    check(keel_json_scan_string_run(address, text.size(), 0) == -2, "JSON scanner rejects malformed UTF-8");
    text.fill('a');
    check(keel_json_scan_string_run(address, text.size(), 0) == -1, "JSON scanner reports unterminated strings");
}

#if !defined(_WIN32)
static void run_stack_lifetime_fixture(const std::filesystem::path& directory,
                                      const std::filesystem::path& executable,
                                      std::initializer_list<const char*> arguments,
                                      const char* output) {
    std::vector<char*> argv{const_cast<char*>(executable.c_str())};
    for (auto* argument : arguments) argv.push_back(const_cast<char*>(argument));
    argv.push_back(nullptr);
    const auto cache = directory / "cache";
    const pid_t child = fork();
    check(child >= 0, "fork stack lifetime fixture");
    if (child == 0) {
        if (chdir(directory.c_str()) != 0 ||
            setenv("KEEL_CACHE_DIR", cache.c_str(), 1) != 0 ||
            setenv("KEEL_GLOBAL_CACHE_DIR", cache.c_str(), 1) != 0 ||
            setenv("KEEL_STACK_SLAB", "0", 1) != 0) _exit(127);
        const int fd = open(output, O_CREAT | O_TRUNC | O_WRONLY, 0600);
        if (fd < 0 || dup2(fd, STDOUT_FILENO) < 0) _exit(127);
        if (fd != STDOUT_FILENO) close(fd);
        execv(executable.c_str(), argv.data());
        _exit(127);
    }
    int status = 0;
    check(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0,
          "stack lifetime fixture subprocess failed");
}

static void test_aggregate_stack_lifetimes() {
    namespace fs = std::filesystem;
    static_assert(KEEL_CORO_STACK_SIZE == 512 * 1024);
    constexpr int branches = 40;
    constexpr int elements = 2048;
    constexpr int largest_bytes = (elements + branches) * sizeof(int64_t);
    constexpr int call_branches = 8;
    static_assert(branches * elements * sizeof(int64_t) > KEEL_CORO_STACK_SIZE);

    const auto build = fs::current_path();
    const auto compiler = build / "keelc";
    if (!fs::exists(compiler)) {
        std::fprintf(stderr, "aggregate stack lifetimes skipped: keelc is missing from the build directory\n");
        return;
    }
    auto scratch = (build / "aggregate-stack-XXXXXX").string();
    check(mkdtemp(scratch.data()) != nullptr, "create stack lifetime fixture directory");
    const fs::path directory(scratch);
    std::ofstream source(directory / "branches.keel");
    source << R"(
import std.task.{TaskMgr}

extern "c" fn keel_coro_current_stack_limit() -> usize
extern "c" fn keel_coro_stack_check(frame_bytes: usize)
extern "c" fn keel_coro_yield()

@inline(.never)
fn stack_branches(arm: i64, read_at: i64) -> i64 {
    assert(unsafe { keel_coro_current_stack_limit() } != 0)
    unsafe { keel_coro_stack_check(393216) }
)";
    for (int arm = 0; arm < branches; ++arm) {
        const bool byte_array = arm == branches - 1;
        const int length = byte_array ? largest_bytes : elements + arm;
        source << "    if arm == " << arm << " {\n"
               << "        let branch_slot: [" << length << ']' << (byte_array ? "u8" : "i64") << " = [";
        // A literal list stores the initializer directly. Repetition lowers via
        // a full aggregate load and can introduce independent machine spill slots.
        for (int i = 0; i < length; ++i) {
            if (i != 0) source << ", ";
            source << arm + 1;
        }
        source << "]\n"
               << "        return branch_slot[read_at]" << (byte_array ? " as i64\n" : "\n")
               << "    }\n";
    }
    source << R"(
    return -1
}

@inline(.never)
fn return_array(value: i64) -> [4]i64 {
    return [value; 4]
}

@inline(.never)
fn verify_calls(arm: i64, index: i64, left: String, right: String) {
)";
    for (int arm = 0; arm < call_branches; ++arm) {
        source << "    if arm == " << arm << R"( {
        let mut first = return_array(arm)
        let mut second = return_array(arm + 10)
        first[index] = second[index] + 1
        second[index] = second[index] + 2
        let short = left ++ right
        let long = short ++ " across a second call and a yield"
        unsafe { keel_coro_yield() }
        assert_eq(first[index], arm + 11)
        assert_eq(second[index], arm + 12)
        assert_eq(short, "left:right")
        assert_eq(long, "left:right across a second call and a yield")
        return
    }
)";
    }
    source << R"(
    assert(false)
}

@inline(.never)
fn verify_loop(index: i64) {
    for i in 0..6 {
        let original: [16]i64 = [i; 16]
        let mut copy = original
        copy[index] = i + 1
        assert_eq(original[index], i)
        let mut cleanup_slot: [8]i64 = [0; 8]
        defer { assert_eq(cleanup_slot[index], i + 2) }
        cleanup_slot[index] = i + 2
        verify_calls(i, index, "left:", "right")
        if i < 2 { continue }
        if i == 4 { break }
        unsafe { keel_coro_yield() }
        assert_eq(copy[index], i + 1)
    }
}

fn main() {
    let tasks = TaskMgr.local(2)
    defer tasks.destroy()
    let spawned = tasks.spawn(|| {
)";
    source << "        for arm in 0.." << branches << " {\n";
    source << "            assert_eq(stack_branches(arm, arm + 1), arm + 1)\n"
           << "            assert_eq(stack_branches(arm, " << elements - 1 << " + arm), arm + 1)\n"
           << "        }\n"
           << "        assert_eq(stack_branches(" << branches - 1 << ", " << largest_bytes - 1 << "), "
           << branches << ")\n";
    source << "        for arm in 0.." << call_branches << " {\n";
    source << R"(
            verify_calls(arm, arm % 4, "left:", "right")
        }
        verify_loop(3)
        println("aggregate stack lifetimes PASS")
    })
    assert(match spawned { Ok(_) => true, Err(_) => false })
    assert(tasks.join(0))
}
)";
    source.close();
    check(source.good(), "write stack lifetime fixture");

    run_stack_lifetime_fixture(directory, compiler,
        {"check", "branches.keel", "-O0", "--emit-llvm", "--verify-llvm"}, "branches.ll");
    std::ifstream ir(directory / "branches.ll");
    std::unordered_set<std::string> slots, starts, ends, call_results, call_starts, call_ends;
    int starts_count = 0, concat_count = 0, array_call_count = 0;
    bool largest_aligned = false;
    bool in_branches = false;
    bool in_calls = false;
    const std::string largest_slot = " = alloca [" + std::to_string(largest_bytes) + " x i8], align 8";
    for (std::string line; std::getline(ir, line);) {
        if (line.starts_with("define ")) {
            in_branches = line.contains("@keel_fn_stack_branches(");
            in_calls = line.contains("@keel_fn_verify_calls(");
            continue;
        }
        if (line == "}") in_branches = in_calls = false;
        if (in_calls) {
            if (line.contains("call [4 x i64] @keel_fn_return_array(")) ++array_call_count;
            constexpr std::string_view concat = "call void @keel_str_value_concat(";
            if (const auto call = line.find(concat); call != std::string::npos) {
                ++concat_count;
                std::unordered_set<std::string> operands;
                auto pos = call + concat.size();
                for (int arg = 0; arg < 3; ++arg) {
                    const auto start = line.find('%', pos);
                    const auto end = line.find_first_of(",)", start);
                    check(end != std::string::npos, "concat uses a local slot for each descriptor");
                    auto slot = line.substr(start, end - start);
                    if (arg == 0) call_results.insert(slot);
                    check(operands.insert(std::move(slot)).second, "simultaneous concat operands use separate slots");
                    pos = end + 1;
                }
            }
        }
        if (in_branches) {
            largest_aligned |= line.contains(largest_slot);
            if (const auto alloca = line.find(" = alloca ["); alloca != std::string::npos)
                slots.insert(line.substr(2, alloca - 2));
        }
        if (!in_branches && !in_calls) continue;
        const auto marker = line.find("call void @llvm.lifetime.");
        if (marker == std::string::npos) continue;
        const auto operand = line.find("(ptr ", marker);
        if (operand == std::string::npos) continue;
        const auto end = line.find(')', operand);
        const auto slot = line.substr(operand + 5, end - operand - 5);
        if (line.find(".start.", marker) != std::string::npos) {
            (in_branches ? starts : call_starts).insert(slot);
            if (in_branches) ++starts_count;
        } else if (line.find(".end.", marker) != std::string::npos) {
            (in_branches ? ends : call_ends).insert(slot);
        }
    }
    check(!slots.empty() && slots.size() <= 2 && starts_count >= branches && largest_aligned,
          "O0 folds branch arrays into shared slots with maximum size and alignment");
    for (const auto& slot : slots)
        check(starts.contains(slot) && ends.contains(slot), "each shared aggregate has a bounded IR lifetime");
    check(array_call_count == call_branches * 2 && concat_count == call_branches * 2 && call_results.size() <= 3,
          "O0 retains aggregate returns and reuses the call result storage");
    for (const auto& slot : call_results)
        check(call_starts.contains(slot) && call_ends.contains(slot), "each call result has a bounded IR lifetime");
    ir.clear();
    ir.seekg(0);
    std::string cleanup_capture;
    for (std::string line; std::getline(ir, line);) {
        const auto alloca = line.find(" = alloca [8 x i64]");
        if (line.starts_with("  %with.ctx") && alloca != std::string::npos)
            cleanup_capture = line.substr(2, alloca - 2);
        if (!cleanup_capture.empty() && line.contains("(ptr " + cleanup_capture + ")"))
            check(!line.contains("call void @llvm.lifetime."), "defer context storage keeps its original lifetime");
    }
    check(!cleanup_capture.empty(), "IR contains the aggregate held by the defer context");

    // The call inside stack_branches needs 384 KiB of remaining space. This
    // bounds the actual native frame and its callers to less than 128 KiB.
    for (const auto* level : {"-O0", "-O2"}) {
        run_stack_lifetime_fixture(directory, compiler,
            {"build", "branches.keel", level, "--coro-mode=stackful", "--verify-llvm", "-o", "branches"},
            "build.out");
        run_stack_lifetime_fixture(directory, directory / "branches", {}, "run.out");
        std::ifstream result(directory / "run.out");
        std::string line;
        check(std::getline(result, line) && line == "aggregate stack lifetimes PASS",
              "coroutine completed every stack lifetime check");
    }
    fs::remove_all(directory);
}
#endif

int main() {
#if !defined(_WIN32)
    test_chunk_quarantine();
    test_aggregate_stack_lifetimes();
#endif
    test_thread_exit_with_cached_and_live_arenas();
    test_atomic_budget();
    test_exhausted_scopes_leave_domain_capacity();
    test_domain_shutdown();
    test_concurrent_allocator_audit();
    test_fatal_packet();
    test_fatal_emission();
    test_private_arena_reuse();
    test_private_arena_promotion();
    test_private_arena_thread_caches();
    test_cross_thread_arena_sharing();
    test_private_retirement_race();
    test_chunk_and_budget_race();
    test_chunk_watermark_and_freeze();
    test_chunk_pool_idle_reclaim();
    test_scoped_strings();
    test_json_string_runs();
    test_coroutine_scoped_arena_churn();
    test_scoped_string_scalar_helpers();
    test_scoped_byte_alignment();
    test_scoped_string_buffers();
    test_slab_generations_and_borrows();
    test_os_task_inherited_arena();
    test_migrating_context();
    test_shared_root_string();
    test_manual_clock_and_audit();
    test_allocation_sites_and_audit_json();
    test_allocation_tracking_environment();
    test_domain_resource_tracking();
    test_public_test_domain_frame_binding();
    test_deterministic_sim_replay();
    test_trap_isolation();
    test_nested_trap_isolation();
    test_err_mgr_scope();
    test_nested_err_depth_restore();
#if !defined(_WIN32)
    test_shared_write_lock_forces_abort();
    test_recursive_trap_handler_aborts();
#endif
    test_suspend_inside_isolation_succeeds();
    test_custom_mem_manager();
    test_custom_mem_collection_routing();
    test_custom_mem_descriptor_reuse();
    test_modal_islands();
    test_modal_island_retirement();
    test_local_gc_cycles_and_poisoning();
    test_local_gc_deep_graph();
    test_local_gc_exact_island_edges();
    test_local_gc_quiescence();
    test_local_gc_layouts();
}
