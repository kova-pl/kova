#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_internal.h"

#include <array>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <semaphore>
#include <thread>
#include <unordered_set>
#include <vector>

static void check(bool ok, const char* message) {
    if (!ok) {
        std::fprintf(stderr, "%s\n", message);
        std::abort();
    }
}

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

int main() {
    test_atomic_budget();
    test_domain_shutdown();
    test_fatal_packet();
    test_chunk_and_budget_race();
    test_chunk_watermark_and_freeze();
    test_slab_generations_and_borrows();
}
