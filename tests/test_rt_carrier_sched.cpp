#include "keel/runtime/rt_sync.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_io.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <barrier>
#include <cfenv>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <functional>
#include <semaphore>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#if !defined(_WIN32)
#include <csignal>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace {

using namespace std::chrono_literals;
constexpr uint64_t second_ns = 1'000'000'000;

#if defined(_WIN32) || defined(__SANITIZE_ADDRESS__)
#define TEST_ASAN_FIBERS 1
#elif defined(__has_feature)
#if __has_feature(address_sanitizer)
#define TEST_ASAN_FIBERS 1
#endif
#endif
#if !defined(TEST_ASAN_FIBERS)
#define TEST_ASAN_FIBERS 0
#endif
constexpr bool freeze_supported = TEST_ASAN_FIBERS == 0;

void require(bool check, const char* message) {
    if (check) return;
    std::fprintf(stderr, "%s\n", message);
    std::abort();
}

void test_raw_carrier_smoke() {
    auto* root = keel_current_frame();
    require(!keel_current_carrier().hooks->is_coro, "raw carrier must be thread-backed");
    auto stale = keel_coro_arm_waker();
    require(stale.target, "first arm failed");
    keel_waker_wake(stale);
    require(keel_coro_park_with_waker(stale, 0), "wake before park was lost");
    keel_coro_disarm_waker(stale);

    auto current = keel_coro_arm_waker();
    require(current.target, "second arm failed");
    std::binary_semaphore attempted{0};
    std::thread notifier([&] {
        keel_waker_wake(stale);
        attempted.release();
        auto limit = std::chrono::steady_clock::now() + 2s;
        while (keel_carrier_waker_phase(current) != KEEL_CARRIER_PARKED) {
            require(std::chrono::steady_clock::now() < limit, "stale wake prevented real park");
            std::this_thread::yield();
        }
        keel_waker_wake(current);
        keel_waker_wake(current);
    });
    require(attempted.try_acquire_for(2s), "notifier failed to start");
    require(keel_coro_park_with_waker(current, keel_monotonic_now_ns() + 2 * second_ns),
            "foreign wake was lost");
    require(keel_current_frame() == root, "raw root frame changed");
    notifier.join();
    keel_coro_disarm_waker(current);
    keel_waker_release(current);
    keel_waker_release(stale);

    keel_wait_op_t wait;
    require(keel_wait_op_init(&wait), "wait op init failed");
    require(keel_wait_op_park(&wait, keel_monotonic_now_ns() + 1'000'000) == KEEL_WAIT_TIMED_OUT,
            "raw wait did not expire");
    keel_wait_op_destroy(&wait);
}

void test_wait_arbitration() {
    keel_wait_op_t op;
    require(keel_wait_op_init(&op), "wait operation failed to arm");
    keel_carrier_wait_queue_t queue;
    keel_carrier_wait_queue_init(&queue);
    keel_carrier_wait_node_t first{nullptr, nullptr, nullptr, &op, 0, nullptr, 0};
    keel_carrier_wait_node_t second{nullptr, nullptr, nullptr, &op, 1, nullptr, 0};
    keel_carrier_wait_queue_push(&queue, &first);
    keel_carrier_wait_queue_push(&queue, &second);
    require(queue.head == &first && queue.tail == &second && queue.count == 2,
            "wait registrations were not linked in FIFO order");

    std::atomic<unsigned> winners{0};
    auto contend = [&](size_t index) {
        if (keel_wait_op_try_complete(&op, KEEL_WAIT_COMPLETED, index, index + 100)) ++winners;
    };
    std::thread a(contend, 0), b(contend, 1);
    require(keel_wait_op_park(&op, keel_monotonic_now_ns() + 2 * second_ns) == KEEL_WAIT_COMPLETED,
            "winning wait arm did not notify the carrier");
    a.join();
    b.join();
    require(winners == 1 && op.winning_arm < 2 && op.result == op.winning_arm + 100,
            "wait operation did not publish exactly one winning arm and result");
    require(keel_carrier_wait_queue_remove(&queue, &second) &&
            keel_carrier_wait_queue_remove(&queue, &first) && !queue.head && !queue.tail &&
            queue.count == 0 && !keel_carrier_wait_queue_remove(&queue, &first),
            "wait registration cleanup did not empty the queue");
    keel_wait_op_destroy(&op);
}

void test_stack_pool() {
    keel_stack_pool_t pool;
    require(keel_stack_pool_init(&pool, 2, 1), "stack pool init failed");
    auto* stack = keel_stack_acquire(&pool);
    require(stack != nullptr, "stack acquire failed");
    keel_machine_ctx_t machine{};
    keel_stack_prepare(stack, &machine);
#if !defined(_WIN32)
    long page = sysconf(_SC_PAGESIZE);
    require(page > 0, "OS page size unavailable");
    require(machine.stack_bottom == static_cast<char*>(machine.coro.stack_base) + page,
            "guard does not match the OS page size");
    pid_t guard = fork();
    require(guard >= 0, "fork for guard-page check failed");
    if (guard == 0) {
        rlimit no_core{0, 0};
        setrlimit(RLIMIT_CORE, &no_core);
        std::signal(SIGSEGV, SIG_DFL);
        std::signal(SIGBUS, SIG_DFL);
        *static_cast<volatile char*>(machine.coro.stack_base) = 1;
        _exit(0);
    }
    int status;
    require(waitpid(guard, &status, 0) == guard && WIFSIGNALED(status) &&
            (WTERMSIG(status) == SIGSEGV || WTERMSIG(status) == SIGBUS),
            "guard-page write did not fault");
#endif
    keel_stack_release(&pool, stack);
    auto* reused = keel_stack_acquire(&pool);
    require(reused == stack, "stack pool failed to reuse a returned lease");
    keel_stack_release(&pool, reused);
    auto stats = keel_stack_pool_stats(&pool);
    require(stats.total_allocated == 1 && stats.pool_reused == 1 &&
            stats.live_stacks == 0 && stats.cached_stacks == 1, "incorrect stack stats");
    keel_stack_pool_destroy(&pool);
    require(!pool.head && pool.stats.live_stacks == 0 && pool.stats.cached_stacks == 0,
            "stack pool did not release its mappings");
}

#if defined(__linux__)
size_t linux_mapping_count() {
    auto* maps = std::fopen("/proc/self/maps", "r");
    require(maps, "could not read the Linux process map");
    size_t count = 0;
    char buffer[4096];
    while (size_t bytes = std::fread(buffer, 1, sizeof(buffer), maps)) {
        count += std::count(buffer, buffer + bytes, '\n');
    }
    require(!std::ferror(maps), "could not count Linux VMAs");
    std::fclose(maps);
    return count;
}
#endif

void test_slab_stack_scale() {
    require(!keel_coro_set_slab_stack_size(4096), "invalid slab slot size was accepted");
#if defined(_WIN32)
    require(!keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_DEFAULT_STACK_SIZE),
            "Windows reported slab support for guarded fibers");
#else
    require(keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_DEFAULT_STACK_SIZE),
            "could not enable 32 KiB stacks");
    keel_stack_pool_t pool;
    require(keel_stack_pool_init(&pool, 0, 0), "could not create slab stack pool");
    require(keel_coro_set_slab_stack_size(0), "could not restore stack configuration");
    std::vector<keel_stack_t*> stacks(100'000);
    std::vector<uintptr_t> addresses;
    addresses.reserve(stacks.size());
#if defined(__linux__)
    const size_t maps_before = linux_mapping_count();
#endif
    for (auto*& stack : stacks) {
        stack = keel_stack_acquire(&pool);
        require(stack, "slab pool could not allocate 100,000 slots");
        auto low = reinterpret_cast<uintptr_t>(keel_stack_usable_low(stack));
        auto top = reinterpret_cast<uintptr_t>(keel_stack_usable_top(stack));
        require(top - low == KEEL_CORO_SLAB_DEFAULT_STACK_SIZE, "unexpected slab slot size");
        addresses.push_back(low);
    }
    std::sort(addresses.begin(), addresses.end());
    require(std::adjacent_find(addresses.begin(), addresses.end(), [](auto a, auto b) {
        return b - a < KEEL_CORO_SLAB_DEFAULT_STACK_SIZE;
    }) == addresses.end(), "slab slots overlap");
    const auto live = keel_stack_pool_slab_stats(&pool);
    require(live.active_stacks == stacks.size() && live.slab_count < 800 &&
                live.slab_count * 128 >= stacks.size() && live.vma_count == live.slab_count,
            "100,000 slots exceeded the slab mapping budget");
#if defined(__linux__)
    require(linux_mapping_count() < maps_before + 800,
            "kernel VMA count exceeded the 100,000-slot budget");
#endif
    require(keel_stack_pool_reclaim_all(&pool) == 0, "reclaimed a slab with live stacks");
    for (auto* stack : stacks) keel_stack_release(&pool, stack);
    require(keel_stack_pool_reclaim_all(&pool) == live.slab_count * 128,
            "could not reclaim all idle slabs");
    const auto idle = keel_stack_pool_slab_stats(&pool);
    require(idle.active_stacks == 0 && idle.idle_slabs == live.slab_count &&
                idle.reclaimed_slabs == live.slab_count && keel_stack_pool_reclaim_all(&pool) == 0,
            "idle slab telemetry counted a leak or duplicate reclaim");
    auto* reused = keel_stack_acquire(&pool);
    require(reused && keel_stack_pool_slab_stats(&pool).slab_count == live.slab_count,
            "discarded slab slots were unavailable for reuse");
    keel_stack_release(&pool, reused);
    keel_stack_pool_destroy(&pool);
#endif
}

struct NativeStackCall {
    keel_exec_rec_t* exec{};
    keel_os_thread_id_t thread{};
    uint64_t checksum{};
};

void* native_stack_checksum(void* arg) {
    auto& call = *static_cast<NativeStackCall*>(arg);
    require(!keel_coro_current_stack_limit() && !keel_carrier_on_coro_stack(),
            "systemstack callback is still on a coroutine stack");
    require(keel_os_thread_is_current(call.thread) && keel_task_current_exec() == call.exec,
            "systemstack callback lost its worker or execution");
    keel_coro_stack_check(SIZE_MAX);
    volatile uint8_t big[128 * 1024];
#if !defined(_WIN32)
    if (call.exec) {
        keel_machine_ctx_t native{};
        keel_carrier_copy_stack_bounds(&native);
        auto base = reinterpret_cast<uintptr_t>(native.stack_bottom);
        auto buffer = reinterpret_cast<uintptr_t>(big);
        require(native.stack_bytes >= 8 * 1024 * 1024 && buffer >= base &&
                    buffer - base <= native.stack_bytes - sizeof(big),
                "systemstack callback buffer is outside the worker's native 8 MiB stack");
    }
#endif
    for (size_t i = 0; i < sizeof(big); ++i) big[i] = static_cast<uint8_t>(i * 17 + 31);
    for (size_t i = 0; i < sizeof(big); ++i) call.checksum += big[i];
    return arg;
}

void* nested_systemstack(void* arg) {
    return keel_systemstack_call(native_stack_checksum, arg);
}

int64_t check_oversized_frame(void*) {
    keel_coro_stack_check(SIZE_MAX);
    return 1;
}

void run_systemstack_probe(void*) {
    const auto limit = keel_coro_current_stack_limit();
#if !defined(_WIN32)
    auto* slot = keel_exec_stack(keel_task_current_exec());
    auto base = reinterpret_cast<uintptr_t>(keel_stack_usable_low(slot));
    require(limit == base + KEEL_CORO_GUARD_SIZE &&
                reinterpret_cast<uintptr_t>(keel_stack_usable_top(slot)) - base ==
                    KEEL_CORO_SLAB_SMALL_STACK_SIZE,
            "16 KiB slot did not publish its prologue stack limit");
    keel_coro_stack_check(256);
    keel_trap_info_t info{};
    require(!keel_rt_isolate_call(check_oversized_frame, nullptr, nullptr, nullptr, nullptr, &info) &&
                info.kind == KEEL_TRAP_KIND_QUOTA_EXCEEDED &&
                std::string_view(info.message) == "coroutine stack overflow",
            "oversized frame did not raise a typed stack-overflow trap");
#endif
    NativeStackCall call{keel_task_current_exec(), keel_os_thread_id()};
    require(keel_systemstack_call(nested_systemstack, &call) == &call &&
                call.checksum == UINT64_C(16711680),
            "systemstack returned an incorrect pointer or 128 KiB checksum");
    require(keel_carrier_on_coro_stack() && keel_coro_current_stack_limit() == limit,
            "systemstack did not restore the coroutine stack limit");
}

void run_nested_legacy_probe(void*) {
    keel_task_mgr_t nested;
    keel_task_mgr_init(&nested, KEEL_CONC_LOCAL, 1);
    require(keel_task_mgr_spawn(&nested, run_systemstack_probe, nullptr) == KEEL_SPAWN_OK,
            "could not spawn a nested legacy coroutine");
    keel_task_mgr_shutdown(&nested);
}

void test_systemstack() {
    NativeStackCall call{keel_task_current_exec(), keel_os_thread_id()};
    require(keel_systemstack_call(native_stack_checksum, &call) == &call &&
                call.checksum == UINT64_C(16711680), "native systemstack fast path failed");
#if !defined(_WIN32)
    require(keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_SMALL_STACK_SIZE),
            "could not select a 16 KiB slab stack");
#endif
    auto* ws = keel_ws_sched_create(1, 0);
    require(ws && keel_ws_sched_spawn(ws, run_systemstack_probe, nullptr) == KEEL_SPAWN_OK &&
                keel_ws_sched_spawn(ws, run_nested_legacy_probe, nullptr) == KEEL_SPAWN_OK,
            "could not start systemstack probes");
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 5 * second_ns),
            "systemstack probes did not return");
    keel_ws_sched_destroy(ws);
    require(keel_coro_set_slab_stack_size(0), "could not restore stack configuration");
}

void check_drained(keel_task_stats_t stats, uint64_t expected) {
    require(stats.spawned_total == expected && stats.completed_total == expected &&
            stats.active_tasks == 0, "incorrect scheduler task accounting");
}

void deadline_task(void* arg) {
    auto expected_coro = *static_cast<bool*>(arg);
    require(keel_current_carrier().hooks->is_coro == expected_coro, "wrong carrier kind");
    keel_coro_yield();
    auto waker = keel_coro_arm_waker();
    require(waker.target, "deadline task failed to arm");
    require(!keel_coro_park_with_waker(waker, keel_monotonic_now_ns() + 5'000'000),
            "deadline task woke without a notification");
    keel_coro_disarm_waker(waker);
    keel_waker_release(waker);
}

void test_scheduler_deadlines() {
    bool virtual_task = true, thread_task = false;
    auto* ws = keel_ws_sched_create(1, 1);
    require(ws && keel_ws_sched_spawn(ws, deadline_task, &virtual_task) == KEEL_SPAWN_OK,
            "could not start a virtual task");
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 2 * second_ns),
            "virtual task deadline stalled");
    check_drained(keel_ws_sched_stats(ws), 1);
    keel_ws_sched_destroy(ws);

    auto* local = keel_local_sched_create(1);
    require(local && keel_local_sched_spawn(local, deadline_task, &virtual_task) == KEEL_SPAWN_OK,
            "could not start a local task");
    require(keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 2 * second_ns),
            "local task deadline stalled");
    check_drained(keel_local_sched_stats(local), 1);
    keel_local_sched_destroy(local);

    auto* os = keel_os_sched_create(1);
    require(os && keel_os_sched_spawn(os, deadline_task, &thread_task) == KEEL_SPAWN_OK,
            "could not start an OS task");
    require(keel_os_sched_wait_idle(os, keel_monotonic_now_ns() + 2 * second_ns),
            "OS task deadline stalled");
    check_drained(keel_os_sched_stats(os), 1);
    keel_os_sched_destroy(os);
}

struct DeadlineStarvation {
    std::binary_semaphore parking{0};
    std::atomic<bool> waiter_done{false};
    std::atomic<bool> stop{false};
    bool notified = true;
};

void signal_park(void* arg, keel_switch_stage_t stage) {
    if (stage == KEEL_SWITCH_BEFORE_PARK)
        static_cast<std::binary_semaphore*>(arg)->release();
}

void deadline_waiter(void* arg) {
    auto& test = *static_cast<DeadlineStarvation*>(arg);
    keel_carrier_set_switch_observer(signal_park, &test.parking);
    auto waker = keel_coro_arm_waker();
    require(waker.target, "deadline waiter failed to arm");
    test.notified = keel_coro_park_with_waker(waker, keel_monotonic_now_ns() + 100'000'000);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    keel_coro_disarm_waker(waker);
    keel_waker_release(waker);
    test.waiter_done.store(true, std::memory_order_release);
}

void yielding_worker(void* arg) {
    auto& test = *static_cast<DeadlineStarvation*>(arg);
    while (!test.stop.load(std::memory_order_acquire) &&
           !test.waiter_done.load(std::memory_order_acquire)) {
        keel_coro_yield();
    }
}

void test_deadline_not_starved_by_yield() {
    DeadlineStarvation test;
    auto* ws = keel_ws_sched_create(1, 0);
    require(ws && keel_ws_sched_spawn(ws, deadline_waiter, &test) == KEEL_SPAWN_OK,
            "could not start deadline starvation waiter");
    require(test.parking.try_acquire_for(2s), "deadline waiter did not park");
    require(keel_ws_sched_spawn(ws, yielding_worker, &test) == KEEL_SPAWN_OK,
            "could not start yielding worker");
    bool idle = keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 750'000'000);
    test.stop.store(true, std::memory_order_release);
    if (!idle) {
        require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 2 * second_ns),
                "yielding worker did not stop after the starvation check");
    }
    require(idle && test.waiter_done.load(std::memory_order_acquire) && !test.notified,
            "a yielding task starved an expired scheduler deadline");
    check_drained(keel_ws_sched_stats(ws), 2);
    keel_ws_sched_destroy(ws);
}

void test_recycled_stack_fp_state() {
    const int original = std::fegetround();
    auto* local = keel_local_sched_create(1);
    require(local && std::fesetround(FE_UPWARD) == 0, "could not initialize FP state test");
    auto task = [](void*) {
        require(std::fegetround() == FE_UPWARD, "recycled stack inherited the previous task's FP state");
        require(std::fesetround(FE_DOWNWARD) == 0, "could not change task FP state");
    };
    for (unsigned i = 0; i < 2; ++i) {
        require(keel_local_sched_spawn(local, task, nullptr) == KEEL_SPAWN_OK &&
                keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 2 * second_ns),
                "FP state task did not drain");
        require(std::fegetround() == FE_UPWARD, "task FP state leaked into the scheduler");
    }
    require(keel_local_sched_stack_stats(local).pool_reused == 1, "FP state test did not reuse a stack");
    keel_local_sched_destroy(local);
    require(std::fesetround(original) == 0, "could not restore test FP state");
}

void test_recycled_fiber_lifetime() {
    if (!keel_stack_can_cache_locally(nullptr)) return;
    auto* local = keel_local_sched_create(0);
    require(local != nullptr, "could not create fiber recycling scheduler");
    struct Lease {
        uintptr_t record = 0;
        keel_stack_t* stack = nullptr;
        keel_carrier_waker_t stale{};
        bool retain_waker = false;
    };
    auto task = [](void* arg) {
        auto& lease = *static_cast<Lease*>(arg);
        require(!keel_task_is_canceled(), "a recycled record inherited cancellation");
        auto* rec = keel_task_current_exec();
        lease.record = reinterpret_cast<uintptr_t>(rec);
        lease.stack = keel_exec_stack(rec);
        if (lease.retain_waker) {
            lease.stale = keel_coro_arm_waker();
            require(lease.stale.target != nullptr, "could not arm retained waker");
            keel_coro_disarm_waker(lease.stale);
        }
        keel_task_cancel_current();
    };
    auto run = [&](Lease& lease) {
        require(keel_local_sched_spawn(local, task, &lease) == KEEL_SPAWN_OK &&
                    keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 2 * second_ns),
                "fiber recycling task did not drain");
    };
    Lease first{}, second{.retain_waker = true}, third{};
    run(first);
    run(second);
    require(first.record == second.record && first.stack == second.stack,
            "the same carrier did not reuse the record and its guarded stack");
    run(third);
    require(second.record != third.record && keel_carrier_waker_phase(second.stale) == KEEL_CARRIER_DONE,
            "a retained waker outlived its fiber record");
    keel_waker_wake(second.stale);

    constexpr size_t burst = 10'000;
    std::atomic<size_t> visits{0};
    auto visit = [](void* arg) { static_cast<std::atomic<size_t>*>(arg)->fetch_add(1); };
    for (size_t i = 0; i < burst; ++i) {
        require(keel_local_sched_spawn(local, visit, &visits) == KEEL_SPAWN_OK, "fiber burst admission failed");
    }
    require(keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 10 * second_ns) && visits == burst,
            "fiber burst did not complete exactly once");
    const auto idle = keel_local_sched_stack_stats(local);
    require(idle.live_stacks == 0 && idle.cached_stacks <= 64 + KEEL_EXEC_CACHE_CAPACITY,
            "fiber burst retained more than the cache bounds");
    require(keel_local_sched_reclaim_idle_stacks(local) == idle.cached_stacks,
            "idle reclaim missed a carrier stack");
    run(third);
    keel_local_sched_destroy(local);
    keel_waker_wake(second.stale);
    keel_waker_release(second.stale);
}

struct ReclaimRace {
    explicit ReclaimRace(keel_ws_sched_t* scheduler) : sched(scheduler), phase(2) {}

    keel_ws_sched_t* sched;
    std::barrier<> phase;
    std::binary_semaphore spawned{0};
    std::binary_semaphore child_release{0};
    std::binary_semaphore finish{0};
};

void reclaim_child(void* arg) {
    auto& race = *static_cast<ReclaimRace*>(arg);
    require(race.child_release.try_acquire_for(10s), "reclaim child did not finish");
}

void reclaim_spawner(void* arg) {
    auto& race = *static_cast<ReclaimRace*>(arg);
    race.phase.arrive_and_wait();
    require(keel_ws_sched_spawn(race.sched, reclaim_child, &race) == KEEL_SPAWN_OK,
            "reclaim spawner could not publish its child");
    race.spawned.release();
    require(race.finish.try_acquire_for(10s), "reclaim spawner did not finish");
}

void finish_immediately(void*) {}

void test_concurrent_idle_stack_reclaim() {
    if (!keel_stack_can_cache_locally(nullptr)) return;
    auto* sched = keel_ws_sched_create(1, 0);
    require(sched, "could not create reclaim scheduler");
    ReclaimRace race{sched};
    constexpr unsigned rounds = 256;
    for (unsigned round = 0; round < rounds; ++round) {
        const size_t warm = KEEL_EXEC_CACHE_CAPACITY - (round ? 2 : 0);
        for (size_t i = 0; i < warm; ++i) {
            require(keel_ws_sched_spawn(sched, finish_immediately, nullptr) == KEEL_SPAWN_OK,
                    "could not warm the carrier fiber cache");
        }
        require(keel_ws_sched_wait_idle(sched, keel_monotonic_now_ns() + 10 * second_ns),
                "carrier fiber cache warmup did not drain");
        require(keel_ws_sched_stack_stats(sched).cached_stacks == KEEL_EXEC_CACHE_CAPACITY,
                "carrier fiber cache did not retain exactly its warm leases");

        require(keel_ws_sched_spawn(sched, reclaim_spawner, &race) == KEEL_SPAWN_OK,
                "could not spawn reclaim racer");
        race.phase.arrive_and_wait();
        (void)keel_ws_sched_reclaim_idle_stacks(sched);
        require(race.spawned.try_acquire_for(10s), "reclaim racer did not publish its child");
        require(keel_ws_sched_stack_stats(sched).cached_stacks == 0,
                "idle reclaim missed a carrier fiber cache lease");

        race.child_release.release();
        race.finish.release();
        require(keel_ws_sched_wait_idle(sched, keel_monotonic_now_ns() + 10 * second_ns),
                "reclaim racer did not drain");
    }
    const auto idle = keel_ws_sched_stack_stats(sched);
    require(keel_ws_sched_reclaim_idle_stacks(sched) == idle.cached_stacks &&
                keel_ws_sched_stack_stats(sched).cached_stacks == 0,
            "final idle reclaim missed cached carrier leases");
    keel_ws_sched_destroy(sched);
}

void acquire(std::binary_semaphore& semaphore, const char* message) {
    require(semaphore.try_acquire_for(10s), message);
}

template <class Predicate>
void eventually(Predicate predicate, const char* message) {
    auto limit = std::chrono::steady_clock::now() + 10s;
    while (!predicate()) {
        require(std::chrono::steady_clock::now() < limit, message);
        std::this_thread::yield();
    }
}

enum class WakePoint { before_park, before_block, after_switch, stale_while_parked };

struct ParkStress {
    static constexpr unsigned rounds = 10'000;
    static constexpr unsigned cases = 4;
    static constexpr unsigned episodes = rounds * cases;
    explicit ParkStress(bool coroutine) : coroutine(coroutine) {}

    bool coroutine;
    std::binary_semaphore published{0};
    std::binary_semaphore acknowledged{0};
    keel_carrier_waker_t sent{};
    WakePoint point{};
    std::atomic<unsigned> resumed{0};
    unsigned observed_switches{0};
    bool observing{false};
};

void stress_publish(ParkStress& stress, bool wait_for_ack) {
    keel_waker_retain(stress.sent);
    stress.published.release();
    if (wait_for_ack) acquire(stress.acknowledged, "waker did not acknowledge the park race");
}

void stress_observer(void* arg, keel_switch_stage_t stage) {
    auto& stress = *static_cast<ParkStress*>(arg);
    if (!stress.observing) return;
    if (stage == KEEL_SWITCH_AFTER_RETURN) ++stress.observed_switches;
    if ((stage == KEEL_SWITCH_BEFORE_PARK && stress.point == WakePoint::before_block) ||
        (stage == KEEL_SWITCH_AFTER_RETURN && stress.point == WakePoint::after_switch)) {
        require(keel_carrier_waker_phase(stress.sent) == KEEL_CARRIER_PARKING,
                "switch observer ran after the park handoff");
        stress_publish(stress, true);
    }
}

void stress_waiter(void* arg) {
    auto& stress = *static_cast<ParkStress*>(arg);
    require(keel_current_carrier().hooks->is_coro == stress.coroutine, "unexpected stress carrier");
    keel_carrier_set_switch_observer(stress_observer, arg);
    for (unsigned i = 0; i < ParkStress::episodes; ++i) {
        stress.point = static_cast<WakePoint>(i % ParkStress::cases);
        auto waker = keel_coro_arm_waker();
        require(waker.target, "stress waiter failed to arm");
        stress.sent = waker;
        stress.observing = true;
        // A raw carrier's PARKED phase becomes observable only after the
        // condition wait releases its gate. That is its stack handoff.
        bool queued = stress.point == WakePoint::stale_while_parked ||
                      (!stress.coroutine && stress.point == WakePoint::after_switch);
        if (queued || stress.point == WakePoint::before_park) stress_publish(stress, !queued);

        require(keel_coro_park_with_waker(waker, keel_monotonic_now_ns() + 10 * second_ns),
                "park/unpark stress lost a wake");
        if (queued) acquire(stress.acknowledged, "duplicate wake did not complete");
        require(stress.resumed.fetch_add(1, std::memory_order_relaxed) == i,
                "a park episode resumed twice");
        stress.observing = false;
        keel_coro_disarm_waker(waker);
        keel_waker_release(waker);
    }
    keel_carrier_set_switch_observer(nullptr, nullptr);
}

void stress_notifier(ParkStress& stress) {
    keel_carrier_waker_t previous{};
    for (unsigned i = 0; i < ParkStress::episodes; ++i) {
        acquire(stress.published, "stress waiter did not publish an episode");
        auto waker = stress.sent;
        auto point = stress.point;
        bool parked = point == WakePoint::stale_while_parked ||
                      (!stress.coroutine && point == WakePoint::after_switch);
        if (parked) {
            eventually([&] { return keel_carrier_waker_phase(waker) == KEEL_CARRIER_PARKED; },
                       "carrier never committed to park");
        }
        keel_waker_wake(previous);
        if (parked) {
            require(keel_carrier_waker_phase(waker) == KEEL_CARRIER_PARKED,
                    "a stale waker resumed a later episode");
        }
        keel_waker_wake(waker);
        keel_waker_wake(waker);
        keel_waker_release(previous);
        previous = waker;
        stress.acknowledged.release();
    }
    keel_waker_release(previous);
}

void test_park_stress() {
    ParkStress coro{true};
    auto* ws = keel_ws_sched_create(4, 1);
    require(ws != nullptr, "could not start park stress workers");
    std::thread coro_notifier(stress_notifier, std::ref(coro));
    require(keel_ws_sched_spawn(ws, stress_waiter, &coro) == KEEL_SPAWN_OK, "could not start park stress task");
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 30 * second_ns),
            "virtual park stress did not finish");
    coro_notifier.join();
    check_drained(keel_ws_sched_stats(ws), 1);
    require(coro.resumed == ParkStress::episodes && coro.observed_switches == 3 * ParkStress::rounds,
            "virtual park stress missed an interleaving");
    keel_ws_sched_destroy(ws);

    ParkStress raw{false};
    std::thread raw_waiter(stress_waiter, &raw);
    stress_notifier(raw);
    raw_waiter.join();
    require(raw.resumed == ParkStress::episodes && raw.observed_switches == 0,
            "raw thread did not finish every park episode");
}

struct BlockWorker {
    std::binary_semaphore entered{0};
    std::binary_semaphore leave{0};
    keel_os_thread_id_t id{};
};

void hold_worker(void* arg) {
    auto& worker = *static_cast<BlockWorker*>(arg);
    worker.id = keel_os_thread_id();
    worker.entered.release();
    acquire(worker.leave, "test did not release a blocked worker");
}

struct Migration {
    keel_ws_sched_t* scheduler;
    BlockWorker owner_blocker;
    keel_os_thread_id_t original{};
    keel_os_thread_id_t resumed{};
    keel_context_frame_t* task_frame{};
    std::atomic<unsigned> restored_roots{0};
    keel_domain_t domain{};
    keel_chunk_mgr_t mem_mgr{};
    keel_cancel_state_t cancel{};
};

void check_worker_root(void* arg, keel_switch_stage_t stage) {
    if (stage != KEEL_SWITCH_AFTER_RETURN) return;
    auto& migration = *static_cast<Migration*>(arg);
    auto* root = keel_current_frame();
    static thread_local keel_context_frame_t* worker_root = root;
    require(root == worker_root && root != migration.task_frame && root->domain == nullptr,
            "scheduler did not restore its own worker frame");
    require(!keel_current_carrier().hooks->is_coro &&
            keel_rt_evaluate_trap("test", "scheduler root trap") == KEEL_TRAP_ISOLATE_TASK,
            "task context leaked into scheduler execution");
    migration.restored_roots.fetch_add(1, std::memory_order_relaxed);
}

void migrating_task(void* arg) {
    auto& migration = *static_cast<Migration*>(arg);
    auto initial_frame = keel_current_frame();
    keel_context_frame_t frame{};
    frame.domain = &migration.domain;
    frame.mem_mgr = &migration.mem_mgr;
    frame.cancel_state = &migration.cancel;
    frame.deadline_ns = UINT64_C(0x123456789);
    *keel_current_frame_slot() = &frame;
    migration.task_frame = &frame;
    // Fetch the carrier ID out of line. The compiler can reuse a direct
    // pthread_self() result across a call that actually migrates the task.
    migration.original = keel_os_thread_id();
    keel_rt_enter_shared_write_lock();
    keel_carrier_set_switch_observer(check_worker_root, arg);
    require(std::fesetround(FE_DOWNWARD) == 0, "could not set task rounding mode");
    require(keel_ws_sched_spawn(migration.scheduler, hold_worker, &migration.owner_blocker) == KEEL_SPAWN_OK,
            "could not seed the original worker's deque");

    keel_coro_yield();

    migration.resumed = keel_os_thread_id();
    require(migration.original != migration.resumed, "yielded task did not migrate");
    require(keel_current_frame() == &frame && frame.domain == &migration.domain &&
            frame.mem_mgr == &migration.mem_mgr && frame.cancel_state == &migration.cancel &&
            frame.deadline_ns == UINT64_C(0x123456789), "task frame did not migrate intact");
    require(frame.shared_write_lock_depth == 1 && std::fegetround() == FE_DOWNWARD &&
            keel_rt_evaluate_trap("test", "migrated task trap") == KEEL_TRAP_POISON_AND_ABORT,
            "migration lost task-local lock depth or floating-point control");
    keel_rt_exit_shared_write_lock();
    *keel_current_frame_slot() = initial_frame;
}

void test_forced_migration(keel_ws_sched_t* ws) {
    std::array<BlockWorker, 3> other_workers;
    for (auto& worker : other_workers) {
        require(keel_ws_sched_spawn(ws, hold_worker, &worker) == KEEL_SPAWN_OK, "could not reserve other worker");
    }
    for (auto& worker : other_workers) acquire(worker.entered, "four workers were not running concurrently");

    Migration migration{};
    migration.scheduler = ws;
    require(keel_ws_sched_spawn(ws, migrating_task, &migration) == KEEL_SPAWN_OK, "could not spawn migration task");
    acquire(migration.owner_blocker.entered, "original owner did not take its next local task");
    require(migration.owner_blocker.id == migration.original, "local deque was not seeded by the yielding worker");
    // A is blocked. The first released worker must steal the yielded task.
    other_workers[0].leave.release();
    eventually([&] { return migration.restored_roots.load(std::memory_order_relaxed) == 2; },
               "thief did not dispatch the yielded task with its own root");
    migration.owner_blocker.leave.release();
    for (size_t i = 1; i < other_workers.size(); ++i) other_workers[i].leave.release();

    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 10 * second_ns),
            "work stealing did not drain");
    require(migration.resumed == other_workers[0].id && keel_ws_sched_stats(ws).steal_count > 0,
            "no task moved from the original deque to the thief");
    check_drained(keel_ws_sched_stats(ws), 5);
}

struct IsolatedMigration {
    keel_ws_sched_t* scheduler;
    keel_mpmc_chan_t* channel;
    BlockWorker owner_blocker;
    keel_os_thread_id_t before{}, after{};
    std::array<int, 4> order{};
    size_t count{};
    uintptr_t stack_limit{};
};

struct MigrationCleanup {
    IsolatedMigration* test;
    int id;
};

void record_migration_cleanup(void* arg, keel_cleanup_reason_t reason) {
    auto& cleanup = *static_cast<MigrationCleanup*>(arg);
    auto& test = *cleanup.test;
    require(test.count < test.order.size(), "cleanup ran more than once");
    require(reason == (cleanup.id == 0 ? KEEL_CLEANUP_NORMAL : KEEL_CLEANUP_TRAP),
            "cleanup received the wrong reason");
    require(keel_os_thread_is_current(test.after), "cleanup ran outside the resumed worker");
    test.order[test.count++] = cleanup.id;
}

int64_t migrating_isolate_body(void* arg) {
    auto& test = *static_cast<IsolatedMigration*>(arg);
    keel_cleanup_node_t nodes[4];
    MigrationCleanup callbacks[] = {{&test, 1}, {&test, 2}, {&test, 3}, {&test, 4}};
    keel_cleanup_push(&nodes[0], KEEL_CLEANUP_KIND_DEFER, record_migration_cleanup, &callbacks[0]);
    keel_cleanup_push(&nodes[1], KEEL_CLEANUP_KIND_ERRDEFER, record_migration_cleanup, &callbacks[1]);
    keel_cleanup_push(&nodes[2], KEEL_CLEANUP_KIND_USING, record_migration_cleanup, &callbacks[2]);
    keel_cleanup_push(&nodes[3], KEEL_CLEANUP_KIND_USING, record_migration_cleanup, &callbacks[3]);
    keel_cleanup_disarm(&nodes[3]);
    require(std::fesetround(FE_UPWARD) == 0, "could not set isolated rounding mode");
    require(keel_ws_sched_spawn(test.scheduler, hold_worker, &test.owner_blocker) == KEEL_SPAWN_OK,
            "could not occupy the isolation task's original worker");
    int64_t value = 0;
    require(keel_mpmc_chan_recv_wait(test.channel, &value, nullptr, 0) == KEEL_WAIT_OK && value == 42,
            "isolation task did not receive after parking");
    test.after = keel_os_thread_id();
    require(test.after != test.before && std::fegetround() == FE_UPWARD,
            "isolate did not migrate with its floating-point environment");
    require(keel_coro_current_stack_limit() == test.stack_limit,
            "migration changed the coroutine stack limit");
    NativeStackCall call{keel_task_current_exec(), keel_os_thread_id()};
    require(keel_systemstack_call(native_stack_checksum, &call) == &call &&
                call.checksum == UINT64_C(16711680),
            "systemstack did not select the resumed worker's native stack");
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap after migration");
    return 1;
}

void migrating_isolate(void* arg) {
    auto& test = *static_cast<IsolatedMigration*>(arg);
    test.before = keel_os_thread_id();
    test.stack_limit = keel_coro_current_stack_limit();
    keel_cleanup_node_t outer;
    MigrationCleanup outer_callback{&test, 0};
    keel_cleanup_push(&outer, KEEL_CLEANUP_KIND_DEFER, record_migration_cleanup, &outer_callback);
    auto original_round = std::fegetround();
    require(std::fesetround(FE_DOWNWARD) == 0, "could not set outer rounding mode");
    keel_trap_info_t info{};
    int64_t result = -1;
    require(!keel_rt_isolate_call(migrating_isolate_body, arg, nullptr, nullptr, &result, &info) &&
                info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && result == 0 && info.pc_count > 0 &&
                std::string_view(info.message) == "trap after migration",
            "isolate did not return TrapInfo after migration");
    require(keel_cleanup_top() == &outer && test.count == 3 &&
                std::fegetround() == FE_DOWNWARD && keel_os_thread_is_current(test.after),
            "isolate failed to restore the outer cleanup chain and registers");
    keel_cleanup_unwind_to(nullptr, KEEL_CLEANUP_NORMAL);
    require(test.order == std::array<int, 4>{3, 2, 1, 0}, "cleanup order or disarm was incorrect");
    require(std::fesetround(original_round) == 0, "could not restore rounding mode");
}

void test_isolate_migrates_after_park() {
    IsolatedMigration test{};
#if !defined(_WIN32)
    require(keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_DEFAULT_STACK_SIZE),
            "could not enable slab stacks for migration");
#endif
    test.scheduler = keel_ws_sched_create(2, 0);
    require(keel_coro_set_slab_stack_size(0), "could not restore stack configuration");
    test.channel = keel_mpmc_chan_create(1);
    require(test.scheduler && test.channel, "could not create isolation migration resources");
    BlockWorker receiver_worker;
    require(keel_ws_sched_spawn(test.scheduler, hold_worker, &receiver_worker) == KEEL_SPAWN_OK,
            "could not reserve the second worker");
    acquire(receiver_worker.entered, "second worker did not start");
    require(keel_ws_sched_spawn(test.scheduler, migrating_isolate, &test) == KEEL_SPAWN_OK,
            "could not spawn the isolation task");
    acquire(test.owner_blocker.entered, "isolation did not park on the channel");
    require(keel_mpmc_chan_try_send(test.channel, 42), "could not wake parked isolation");
    receiver_worker.leave.release();
    eventually([&] { return keel_ws_sched_stats(test.scheduler).completed_total >= 2; },
               "isolation did not finish on the second worker");
    test.owner_blocker.leave.release();
    require(keel_ws_sched_wait_idle(test.scheduler, keel_monotonic_now_ns() + 5 * second_ns),
            "isolation migration scheduler did not drain");
    require(test.before == test.owner_blocker.id && test.after == receiver_worker.id && test.count == 4,
            "isolate did not park and recover on distinct workers");
    keel_ws_sched_destroy(test.scheduler);
    keel_mpmc_chan_destroy(test.channel);
}

constexpr unsigned work_slices = 32;
constexpr unsigned ops_per_slice = 1024;

struct ChurnTask {
    uint64_t result;
    unsigned slices = 0;
};

uint64_t work_slice(uint64_t val) {
    for (unsigned i = 0; i < ops_per_slice; ++i) val = (val ^ (val >> 17)) * UINT64_C(0x9e3779b97f4a7c15);
    return val;
}

void churn_task(void* arg) {
    auto& task = *static_cast<ChurnTask*>(arg);
    auto* frame = keel_current_frame();
    for (unsigned i = 0; i < work_slices; ++i) {
        require(keel_current_frame() == frame && task.slices == i, "churn task frame or execution count changed");
        task.result = work_slice(task.result);
        ++task.slices;
        keel_coro_yield();
    }
}

void test_work_stealing_and_stack_churn() {
    auto* ws = keel_ws_sched_create(4, 0);
    require(ws && keel_ws_sched_num_workers(ws) == 4, "incorrect worker limit");
    test_forced_migration(ws);
    constexpr uint64_t batches = 3, batch_size = 96;
    for (uint64_t batch = 0; batch < batches; ++batch) {
        std::array<ChurnTask, batch_size> tasks{};
        for (size_t i = 0; i < tasks.size(); ++i) {
            tasks[i].result = batch * batch_size + i + 1;
            require(keel_ws_sched_spawn(ws, churn_task, &tasks[i]) == KEEL_SPAWN_OK, "stack churn admission failed");
        }
        require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 10 * second_ns), "stack churn did not drain");
        for (size_t i = 0; i < tasks.size(); ++i) {
            uint64_t expect = batch * batch_size + i + 1;
            for (unsigned slice = 0; slice < work_slices; ++slice) expect = work_slice(expect);
            require(tasks[i].slices == work_slices && tasks[i].result == expect, "stack churn lost or duplicated work");
        }
    }

    auto stack_stats = keel_ws_sched_stack_stats(ws);
    require(stack_stats.pool_reused > 0 && stack_stats.live_stacks == 0 && stack_stats.cached_stacks <= 64 + 4 * KEEL_EXEC_CACHE_CAPACITY,
            "stack pool reuse or live count was incorrect after task drain");
    check_drained(keel_ws_sched_stats(ws), 5 + batches * batch_size);

    uint64_t dispatches = 0;
    for (size_t i = 0; i < keel_ws_sched_num_workers(ws); ++i) {
        keel_ws_worker_stats_t worker{};
        require(keel_ws_sched_worker_stats(ws, i, &worker) && worker.dispatch_count > 0,
                "a worker did not execute tasks");
        dispatches += worker.dispatch_count;
    }
    require(dispatches == 6 + batches * batch_size * (1 + work_slices),
            "per-worker dispatch counts lost or duplicated work");
    keel_ws_sched_destroy(ws);
}

struct RemoteWait {
    explicit RemoteWait(bool coroutine) : coroutine(coroutine) {}
    bool coroutine;
    keel_os_thread_id_t entered_on{};
    keel_os_thread_id_t resumed_on{};
    std::binary_semaphore armed{0};
    keel_carrier_waker_t waker{};
};

void remote_wait(void* arg) {
    auto& wait = *static_cast<RemoteWait*>(arg);
    wait.entered_on = keel_os_thread_id();
    require(keel_current_carrier().hooks->is_coro == wait.coroutine, "blocking task used the wrong carrier");
    auto* frame = keel_current_frame();
    auto waker = keel_coro_arm_waker();
    require(waker.target, "remote wait arm failed");
    keel_waker_retain(waker);
    wait.waker = waker;
    wait.armed.release();
    require(keel_coro_park_with_waker(waker, keel_monotonic_now_ns() + 10 * second_ns),
            "remote wake timed out");
    keel_coro_disarm_waker(waker);
    keel_waker_release(waker);
    wait.resumed_on = keel_os_thread_id();
    require(wait.entered_on == wait.resumed_on && keel_current_frame() == frame,
            "a pinned execution moved to another OS thread");
}

void test_local_affinity() {
    auto* local = keel_local_sched_create(1);
    require(local != nullptr, "could not create a local scheduler");
    RemoteWait wait{true};
    std::binary_semaphore admitted{0}, may_wake{0};
    std::thread notifier([&] {
        require(keel_local_sched_spawn(local, remote_wait, &wait) == KEEL_SPAWN_OK, "local inbound spawn failed");
        require(!keel_local_sched_wait_idle(local, 0), "foreign thread drove a local scheduler");
        admitted.release();
        acquire(wait.armed, "local task did not arm");
        acquire(may_wake, "local drain did not return");
        require(keel_carrier_waker_phase(wait.waker) == KEEL_CARRIER_PARKED, "local waiter was never parked");
        keel_waker_wake(wait.waker);
    });
    acquire(admitted, "local scheduler did not accept foreign spawn");
    require(!keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 50'000'000),
            "local wait_idle ignored an active parked task");
    auto stats = keel_local_sched_stats(local);
    require(stats.active_tasks == 1 && stats.spawned_total == 1 && stats.completed_total == 0,
            "local wait timeout changed task accounting");
    require(keel_local_sched_spawn(local, remote_wait, &wait) == KEEL_SPAWN_OVERLOADED,
            "parked local task did not consume capacity");
    may_wake.release();
    require(keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 10 * second_ns),
            "remote wake failed to drain local task");
    notifier.join();
    require(keel_os_thread_is_current(wait.resumed_on), "local task did not resume on the creating thread");
    check_drained(keel_local_sched_stats(local), 1);
    require(keel_local_sched_stack_stats(local).live_stacks == 0, "local stack remained checked out");
    keel_local_sched_destroy(local);
    keel_waker_wake(wait.waker); // A retained waker is safe after its manager has been destroyed.
    keel_waker_release(wait.waker);
}

void test_os_manager() {
    auto* os = keel_os_sched_create(2);
    require(os != nullptr, "could not create OS scheduler");
    RemoteWait first{false}, second{false};
    require(keel_os_sched_spawn(os, remote_wait, &first) == KEEL_SPAWN_OK &&
            keel_os_sched_spawn(os, remote_wait, &second) == KEEL_SPAWN_OK,
            "OS manager failed to spawn two threads");
    acquire(first.armed, "first OS task did not arm");
    acquire(second.armed, "second OS task did not arm");
    require(first.entered_on != second.entered_on && !keel_os_thread_is_current(first.entered_on) &&
            !keel_os_thread_is_current(second.entered_on), "OS manager did not use one OS thread per task");
    eventually([&] {
        return keel_carrier_waker_phase(first.waker) == KEEL_CARRIER_PARKED &&
               keel_carrier_waker_phase(second.waker) == KEEL_CARRIER_PARKED;
    }, "OS tasks did not enter the condition wait");
    require(keel_os_sched_spawn(os, remote_wait, &first) == KEEL_SPAWN_OVERLOADED,
            "parked OS tasks did not consume capacity");
    require(!keel_os_sched_wait_idle(os, keel_monotonic_now_ns() + 1'000'000),
            "OS scheduler returned while its tasks were parked");
    keel_waker_wake(first.waker);
    keel_waker_wake(second.waker);
    require(keel_os_sched_wait_idle(os, keel_monotonic_now_ns() + 10 * second_ns), "OS scheduler did not drain");
    check_drained(keel_os_sched_stats(os), 2);
    keel_os_sched_destroy(os);
    keel_waker_wake(first.waker);
    keel_waker_release(first.waker);
    keel_waker_release(second.waker);
}

void test_worker_idle_sleep() {
    auto* ws = keel_ws_sched_create(4, 0);
    require(ws != nullptr, "could not create workers for idle sleep test");
    auto all_sleeping = [ws] {
        for (size_t i = 0; i < keel_ws_sched_num_workers(ws); ++i) {
            keel_ws_worker_stats_t worker{};
            if (!keel_ws_sched_worker_stats(ws, i, &worker) || !worker.sleeping || worker.idle_wait_count == 0)
                return false;
        }
        return true;
    };
    eventually(all_sleeping, "idle workers did not enter the condition wait");
    std::this_thread::sleep_for(20ms);
    require(all_sleeping(), "idle workers did not stay asleep");

    std::atomic<uint64_t> visits{0};
    auto visit = [](void* arg) { ++*static_cast<std::atomic<uint64_t>*>(arg); };
    std::thread producer([&] {
        for (uint64_t i = 1; i <= 128; ++i) {
            eventually(all_sleeping, "worker did not sleep again after drain");
            require(keel_ws_sched_spawn(ws, visit, &visits) == KEEL_SPAWN_OK,
                    "foreign thread could not inject ready work");
            require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 10 * second_ns) && visits == i,
                    "idle workers missed a foreign enqueue");
        }
    });
    producer.join();
    check_drained(keel_ws_sched_stats(ws), 128);
    keel_ws_sched_destroy(ws);

    auto* defaults = keel_ws_sched_create(0, 0);
    require(defaults && keel_ws_sched_num_workers(defaults) >= 2, "default manager uses fewer than two workers");
    keel_ws_sched_destroy(defaults);
}

constexpr unsigned pingpong_pairs = 4;
constexpr unsigned pingpong_rounds = 20'000;

struct PingPong {
    keel_mpmc_chan_t* ping = nullptr;
    keel_mpmc_chan_t* pong = nullptr;
    std::atomic<unsigned> rounds{0};
};

void pingpong_initiator(void* arg) {
    auto& pair = *static_cast<PingPong*>(arg);
    for (unsigned i = 0; i < pingpong_rounds; ++i) {
        require(keel_mpmc_chan_send_wait(pair.ping, i + 1, nullptr, 0) == KEEL_WAIT_OK,
                "ping-pong send failed");
        int64_t value = 0;
        require(keel_mpmc_chan_recv_wait(pair.pong, &value, nullptr, 0) == KEEL_WAIT_OK &&
                    value == static_cast<int64_t>(i + 1),
                "ping-pong receive failed");
        pair.rounds.fetch_add(1, std::memory_order_relaxed);
    }
}

void pingpong_responder(void* arg) {
    auto& pair = *static_cast<PingPong*>(arg);
    for (unsigned i = 0; i < pingpong_rounds; ++i) {
        int64_t value = 0;
        require(keel_mpmc_chan_recv_wait(pair.ping, &value, nullptr, 0) == KEEL_WAIT_OK &&
                    value == static_cast<int64_t>(i + 1),
                "ping-pong responder receive failed");
        require(keel_mpmc_chan_send_wait(pair.pong, value, nullptr, 0) == KEEL_WAIT_OK,
                "ping-pong responder send failed");
    }
}

void test_ws_pingpong_wake_stress() {
    auto* ws = keel_ws_sched_create(4, 0);
    require(ws != nullptr, "could not create ping-pong scheduler");
    std::array<PingPong, pingpong_pairs> pairs{};
    for (auto& pair : pairs) {
        pair.ping = keel_mpmc_chan_create(1);
        pair.pong = keel_mpmc_chan_create(1);
        require(pair.ping && pair.pong, "could not create ping-pong channels");
        require(keel_ws_sched_spawn(ws, pingpong_initiator, &pair) == KEEL_SPAWN_OK &&
                    keel_ws_sched_spawn(ws, pingpong_responder, &pair) == KEEL_SPAWN_OK,
                "could not spawn ping-pong tasks");
    }
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 30 * second_ns),
            "ping-pong wake stress did not drain");
    for (auto& pair : pairs) {
        require(pair.rounds.load(std::memory_order_relaxed) == pingpong_rounds,
                "ping-pong wake stress lost a round");
    }
    check_drained(keel_ws_sched_stats(ws), pingpong_pairs * 2);
    keel_ws_sched_destroy(ws);
    for (auto& pair : pairs) {
        keel_mpmc_chan_destroy(pair.ping);
        keel_mpmc_chan_destroy(pair.pong);
    }
}

constexpr unsigned destroy_race_tasks = 4;
constexpr unsigned destroy_race_rounds = 100;

struct DestroyRace {
    std::binary_semaphore armed{0};
    keel_carrier_waker_t waker{};
    std::atomic<bool> resumed{false};
};

void destroy_race_task(void* arg) {
    auto& race = *static_cast<DestroyRace*>(arg);
    auto waker = keel_coro_arm_waker();
    require(waker.target, "destroy-race task failed to arm");
    race.waker = waker;
    keel_waker_retain(waker);
    race.armed.release();
    bool notified = keel_coro_park_with_waker(waker, keel_monotonic_now_ns() + 10 * second_ns);
    keel_coro_disarm_waker(waker);
    keel_waker_release(waker);
    require(notified, "destroy-race task lost its wake");
    race.resumed.store(true, std::memory_order_release);
}

void test_wake_vs_destroy() {
    for (unsigned round = 0; round < destroy_race_rounds; ++round) {
        auto* ws = keel_ws_sched_create(4, 0);
        require(ws != nullptr, "could not create destroy-race scheduler");
        std::array<DestroyRace, destroy_race_tasks> races{};
        for (auto& race : races) {
            require(keel_ws_sched_spawn(ws, destroy_race_task, &race) == KEEL_SPAWN_OK,
                    "could not spawn destroy-race task");
        }
        for (auto& race : races) acquire(race.armed, "destroy-race task did not arm");
        eventually([&] {
            for (auto& race : races) {
                if (keel_carrier_waker_phase(race.waker) != KEEL_CARRIER_PARKED) return false;
            }
            return true;
        }, "destroy-race tasks did not park");

        std::binary_semaphore go{0};
        std::thread waker([&] {
            go.acquire();
            for (auto& race : races) keel_waker_wake(race.waker);
            for (auto& race : races) keel_waker_release(race.waker);
        });
        go.release();
        keel_ws_sched_destroy(ws);
        waker.join();
        for (auto& race : races) {
            require(race.resumed.load(std::memory_order_acquire),
                    "destroy raced a wake and lost the task");
        }
    }
}

struct RunNextFairness {
    keel_mpmc_chan_t* ping = nullptr;
    keel_mpmc_chan_t* pong = nullptr;
    std::atomic<bool> stop{false};
    std::atomic<unsigned> pings{0};
    std::atomic<unsigned> yields{0};
    keel_completion_t never;
    std::atomic<bool> deadline_done{false};
    std::atomic<bool> deadline_timed_out{false};
};

constexpr uint64_t fairness_wait_ns = 50'000'000;

uint64_t fairness_deadline() { return keel_monotonic_now_ns() + fairness_wait_ns; }

void fairness_ping(void* arg) {
    auto& test = *static_cast<RunNextFairness*>(arg);
    while (!test.stop.load(std::memory_order_acquire)) {
        if (keel_mpmc_chan_send_wait(test.ping, 1, nullptr, fairness_deadline()) != KEEL_WAIT_OK) {
            break;
        }
        int64_t value = 0;
        if (keel_mpmc_chan_recv_wait(test.pong, &value, nullptr, fairness_deadline()) !=
            KEEL_WAIT_OK) {
            break;
        }
        test.pings.fetch_add(1, std::memory_order_relaxed);
    }
}

void fairness_pong(void* arg) {
    auto& test = *static_cast<RunNextFairness*>(arg);
    while (!test.stop.load(std::memory_order_acquire)) {
        int64_t value = 0;
        if (keel_mpmc_chan_recv_wait(test.ping, &value, nullptr, fairness_deadline()) !=
            KEEL_WAIT_OK) {
            break;
        }
        if (keel_mpmc_chan_send_wait(test.pong, value, nullptr, fairness_deadline()) !=
            KEEL_WAIT_OK) {
            break;
        }
    }
}

void fairness_deadline_task(void* arg) {
    auto& test = *static_cast<RunNextFairness*>(arg);
    auto status = keel_completion_wait(&test.never, nullptr,
                                       static_cast<int64_t>(keel_monotonic_now_ns() + 30'000'000));
    test.deadline_timed_out.store(status == KEEL_WAIT_TIMED_OUT, std::memory_order_relaxed);
    test.deadline_done.store(true, std::memory_order_release);
}

void fairness_yielder(void* arg) {
    auto& test = *static_cast<RunNextFairness*>(arg);
    while (!test.stop.load(std::memory_order_acquire)) {
        test.yields.fetch_add(1, std::memory_order_relaxed);
        keel_coro_yield();
    }
}

void test_run_next_fairness() {
    auto* ws = keel_ws_sched_create(1, 0);
    require(ws != nullptr, "could not create fairness scheduler");
    RunNextFairness test;
    test.ping = keel_mpmc_chan_create(1);
    test.pong = keel_mpmc_chan_create(1);
    require(test.ping && test.pong, "could not create fairness channels");
    keel_completion_init(&test.never);
    require(keel_ws_sched_spawn(ws, fairness_ping, &test) == KEEL_SPAWN_OK &&
                keel_ws_sched_spawn(ws, fairness_pong, &test) == KEEL_SPAWN_OK &&
                keel_ws_sched_spawn(ws, fairness_deadline_task, &test) == KEEL_SPAWN_OK,
            "could not spawn fairness tasks");
    eventually([&] { return test.pings.load(std::memory_order_relaxed) > 100; },
               "run_next ping-pong did not start");
    require(keel_ws_sched_spawn(ws, fairness_yielder, &test) == KEEL_SPAWN_OK,
            "could not spawn fairness yielder");
    eventually([&] {
        return test.deadline_done.load(std::memory_order_acquire) &&
               test.yields.load(std::memory_order_relaxed) >= 1000;
    }, "run_next starved a queued task or an expired deadline");
    test.stop.store(true, std::memory_order_release);
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 10 * second_ns),
            "run_next fairness stress did not drain");
    require(test.deadline_timed_out.load(std::memory_order_relaxed),
            "fairness deadline woke for the wrong reason");
    check_drained(keel_ws_sched_stats(ws), 4);
    keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(test.ping);
    keel_mpmc_chan_destroy(test.pong);
}

#if !defined(_WIN32)
void test_below_sp_redzone_boundary() {
    if (!freeze_supported) return;
    auto* stack = keel_stack_acquire(nullptr);
    require(stack, "could not allocate redzone test stack");
    const auto page = static_cast<size_t>(sysconf(_SC_PAGESIZE));
    auto* low = static_cast<char*>(keel_stack_usable_low(stack));
    auto* page_start = low + 2 * page;
    volatile char* redzone_byte = page_start - 1;
    *redzone_byte = 42;
    for (size_t offset : {0, 16, 112, 127}) {
        keel_machine_ctx_t saved{};
#if defined(__aarch64__) || defined(__arm64__)
        saved.coro.ctx.sp = page_start + offset;
#else
        saved.coro.ctx.rsp = page_start + offset;
#endif
        require(keel_stack_reclaim_below_sp(stack, keel_stack_sp(&saved)) == 1,
                "reclaimed the page containing the saved SP redzone");
        require(*redzone_byte == 42, "modified the saved SP redzone");
    }
    require(keel_stack_reclaim_below_sp(stack, low + 1) == 0,
            "redzone crossed the stack's usable low bound");
    require(keel_stack_reclaim_below_sp(stack, page_start + 128) == 2,
            "retained a full page below the saved SP redzone");
    keel_stack_release(nullptr, stack);
}

struct ReclaimProbe {
    uint64_t magic = UINT64_C(0x9e3779b97f4a7c15);
    size_t reclaimed = 0;
};

void deep_touch(unsigned depth, volatile char* sink) {
    volatile char block[2048];
    block[0] = static_cast<char>(depth);
    block[sizeof(block) - 1] = static_cast<char>(depth >> 1);
    if (depth) deep_touch(depth - 1, sink);
    *sink = static_cast<char>(*sink ^ block[0]);
}

void reclaim_probe_task(void* arg) {
    auto& probe = *static_cast<ReclaimProbe*>(arg);
    volatile char sink = 0;
    deep_touch(96, &sink);
    uint64_t live = probe.magic;
    uint64_t* live_ptr = &live;
    auto* rec = keel_current_carrier().carrier;
    probe.reclaimed = keel_stack_reclaim_below_sp(keel_exec_stack(rec), &live);
    require(*live_ptr == probe.magic, "live local above SP did not survive page reclaim");
    *live_ptr ^= 1;
    require(*live_ptr == (probe.magic ^ 1), "reclaimed page clobbered a live local");
}

void test_below_sp_reclaim() {
    auto* ws = keel_ws_sched_create(1, 0);
    ReclaimProbe probe;
    require(ws && keel_ws_sched_spawn(ws, reclaim_probe_task, &probe) == KEEL_SPAWN_OK,
            "could not spawn reclaim probe");
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 5 * second_ns),
            "reclaim probe did not drain");
    if (freeze_supported) {
        require(probe.reclaimed > 0, "deep-then-shallow stack reported no reclaimable pages");
    }
    check_drained(keel_ws_sched_stats(ws), 1);
    keel_ws_sched_destroy(ws);
}

void test_runtime_stack_profiles() {
    if (!freeze_supported) return;
    constexpr std::array options{"KEEL_STACK_RECLAIM_WATERMARK", "KEEL_CORO_FREEZE",
                                 "KEEL_STACK_SLAB", "KEEL_CORO_SLAB_STACKS"};
    std::array<std::string, options.size()> previous;
    std::array<bool, options.size()> present{};
    for (size_t i = 0; i < options.size(); ++i) {
        if (const char* value = std::getenv(options[i])) {
            present[i] = true;
            previous[i] = value;
        }
        require(unsetenv(options[i]) == 0, "could not clear stack profile option");
    }
    auto run = [](bool reclaim, bool freeze, bool slab) {
        auto* sched = keel_local_sched_create(0);
        require(sched, "could not create stack profile scheduler");
        require((keel_local_sched_slab_stats(sched).stack_size != 0) == slab,
                "scheduler selected unexpected stack allocator");
        keel_completion_t gate;
        keel_completion_init(&gate);
        require(keel_local_sched_spawn(sched, [](void* arg) {
                    require(keel_completion_wait(static_cast<keel_completion_t*>(arg), nullptr, 0)
                                == KEEL_WAIT_OK, "profile task failed to resume");
                }, &gate) == KEEL_SPAWN_OK, "could not spawn stack profile task");
        require(!keel_local_sched_wait_idle(sched, keel_monotonic_now_ns() + 5'000'000),
                "expected profile task to park");
        const auto stats = keel_local_sched_stack_stats(sched);
        require((stats.reclaimed_pages > 0) == reclaim, "unexpected automatic stack reclaim");
        require((stats.freeze_count > 0) == freeze, "unexpected stack freeze");
        require(stats.live_stacks == 1, "stackful task did not have a live execution stack");
        keel_completion_signal(&gate);
        require(keel_local_sched_wait_idle(sched, keel_monotonic_now_ns() + second_ns),
                "stack profile task did not drain");
        keel_local_sched_destroy(sched);
    };
    run(false, false, false);
    require(setenv(options[0], "8junk", 1) == 0, "could not set invalid watermark");
    run(false, false, false);
    require(setenv(options[0], "0", 1) == 0, "could not opt into stack reclaim");
    run(true, false, false);
    require(setenv(options[1], "1", 1) == 0, "could not opt into stack freeze");
    run(false, true, false);
    require(setenv(options[3], "1", 1) == 0, "could not select the legacy slab option");
    run(false, false, true);
    require(setenv(options[2], "0", 1) == 0, "could not override the legacy slab option");
    run(false, true, false);
    require(setenv(options[2], "1", 1) == 0, "could not opt into slab stacks");
    run(false, false, true);
    for (size_t i = 0; i < options.size(); ++i) {
        require((present[i] ? setenv(options[i], previous[i].c_str(), 1) : unsetenv(options[i])) == 0,
                "could not restore stack profile option");
    }
}
#endif

struct FreezeTask {
    keel_completion_t* gate;
    uint64_t index;
    std::atomic<unsigned>* resumed;
};

constexpr unsigned freeze_tasks = 5000;

void freeze_task(void* arg) {
    auto& task = *static_cast<FreezeTask*>(arg);
    volatile uint64_t local = UINT64_C(0x5a5a000000000000) ^ task.index;
    volatile uint64_t* local_ptr = &local;
    require(keel_completion_wait(task.gate, nullptr, 0) == KEEL_WAIT_OK,
            "frozen task did not observe completion");
    require(*local_ptr == (UINT64_C(0x5a5a000000000000) ^ task.index),
            "frozen stack local was corrupted across thaw");
    *local_ptr ^= task.index;
    require(local == (UINT64_C(0x5a5a000000000000) ^ task.index ^ task.index),
            "thawed local address no longer aliases its slot");
    task.resumed->fetch_add(1, std::memory_order_relaxed);
}

void test_ws_freeze_scale() {
    auto* ws = keel_ws_sched_create(4, 0);
    require(ws != nullptr, "could not create freeze scheduler");
    keel_ws_sched_set_freeze(ws, true);
    keel_completion_t gate;
    keel_completion_init(&gate);
    std::vector<FreezeTask> tasks(freeze_tasks);
    std::atomic<unsigned> resumed{0};
    for (unsigned i = 0; i < freeze_tasks; ++i) {
        tasks[i] = FreezeTask{&gate, i, &resumed};
        require(keel_ws_sched_spawn(ws, freeze_task, &tasks[i]) == KEEL_SPAWN_OK,
                "could not spawn freeze task");
    }
    auto limit = std::chrono::steady_clock::now() + 30s;
    while (keel_ws_sched_stack_stats(ws).freeze_count < freeze_tasks) {
        require(std::chrono::steady_clock::now() < limit, "tasks did not freeze on park");
        std::this_thread::yield();
    }
    auto frozen = keel_ws_sched_stack_stats(ws);
    require(frozen.frozen_live == freeze_tasks, "frozen live count did not match the parked set");
    require(frozen.live_stacks <= 4, "freeze mode allocated a stack per task");
    require(frozen.frozen_bytes_peak / freeze_tasks < 4096,
            "frozen live slice exceeded the 4 KiB per-task budget");
    keel_completion_signal(&gate);
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 30 * second_ns),
            "frozen tasks did not thaw and drain");
    auto drained = keel_ws_sched_stack_stats(ws);
    require(drained.thaw_count == freeze_tasks && drained.frozen_live == 0 &&
                resumed.load(std::memory_order_relaxed) == freeze_tasks,
            "thaw accounting or task resumption was incomplete");
    check_drained(keel_ws_sched_stats(ws), freeze_tasks);
    keel_ws_sched_destroy(ws);
}

struct PromotionTask {
    keel_completion_t never;
    volatile int local = 7;
    bool resumed = false;
};

void promotion_task(void* arg) {
    auto& task = *static_cast<PromotionTask*>(arg);
    volatile int* local_ptr = &task.local;
    keel_select_arm_t arms[2]{};
    arms[0].kind = KEEL_SELECT_COMPLETION;
    arms[0].as.completion = &task.never;
    arms[1].kind = KEEL_SELECT_DEADLINE;
    arms[1].as.deadline_ns =
        static_cast<int64_t>(keel_monotonic_now_ns() + 50'000'000);
    size_t winner = KEEL_SELECT_NO_ARM;
    require(keel_select_wait(arms, 2, nullptr, 0, &winner) == KEEL_SYNC_WAIT_TIMED_OUT,
            "select deadline did not fire");
    require(winner == 1 && *local_ptr == 7, "promoted task lost its stack local");
    task.resumed = true;
}

void test_pin_freeze_promotion() {
    auto* ws = keel_ws_sched_create(1, 0);
    require(ws != nullptr, "could not create promotion scheduler");
    keel_ws_sched_set_freeze(ws, true);
    PromotionTask task;
    keel_completion_init(&task.never);
    require(keel_ws_sched_spawn(ws, promotion_task, &task) == KEEL_SPAWN_OK,
            "could not spawn promotion task");
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 10 * second_ns) && task.resumed,
            "promotion task did not complete");
    auto stats = keel_ws_sched_stack_stats(ws);
    require(stats.pin_promotions >= 1, "pinned mid-flight task was not promoted");
    check_drained(keel_ws_sched_stats(ws), 1);
    keel_ws_sched_destroy(ws);
}

void mark_carrier_park(void* arg, keel_switch_stage_t stage) {
    if (stage == KEEL_SWITCH_BEFORE_PARK) {
        static_cast<std::atomic<bool>*>(arg)->store(true, std::memory_order_release);
    }
}

struct FrozenSibling {
    keel_completion_t* gate = nullptr;
    uint64_t index = 0;
    std::atomic<unsigned>* resumed = nullptr;
};

void frozen_sibling_task(void* arg) {
    auto& task = *static_cast<FrozenSibling*>(arg);
    volatile uint64_t local = UINT64_C(0x5151000000000000) ^ task.index;
    volatile uint64_t* local_ptr = &local;
    require(keel_completion_wait(task.gate, nullptr, 0) == KEEL_WAIT_OK,
            "frozen sibling did not wake");
    require(*local_ptr == (UINT64_C(0x5151000000000000) ^ task.index),
            "frozen sibling lost its stack local");
    task.resumed->fetch_add(1, std::memory_order_relaxed);
}

struct PinnedHomeTask {
    keel_completion_t gate;
    std::atomic<bool> parked{false};
    std::atomic<unsigned>* resumed = nullptr;
};

void pinned_home_task(void* arg) {
    auto& task = *static_cast<PinnedHomeTask*>(arg);
    volatile uint64_t local = UINT64_C(0x6161000000000000);
    volatile uint64_t* local_ptr = &local;
    keel_carrier_set_switch_observer(mark_carrier_park, &task.parked);
    keel_select_arm_t arms[2]{};
    arms[0].kind = KEEL_SELECT_COMPLETION;
    arms[0].as.completion = &task.gate;
    arms[1].kind = KEEL_SELECT_DEADLINE;
    arms[1].as.deadline_ns = static_cast<int64_t>(keel_monotonic_now_ns() + 30 * second_ns);
    size_t winner = KEEL_SELECT_NO_ARM;
    keel_wait_status_t status = keel_select_wait(arms, 2, nullptr, 0, &winner);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    require(status == KEEL_WAIT_OK && winner == 0 && *local_ptr == UINT64_C(0x6161000000000000),
            "pinned home task lost its stack lease or local");
    task.resumed->fetch_add(1, std::memory_order_relaxed);
}

void test_frozen_sibling_waits_for_pinned_home_ws() {
    auto* ws = keel_ws_sched_create(1, 0);
    require(ws != nullptr, "could not create pinned-home scheduler");
    keel_ws_sched_set_freeze(ws, true);
    keel_completion_t sibling_gate;
    keel_completion_init(&sibling_gate);
    std::atomic<unsigned> resumed{0};
    FrozenSibling sibling{&sibling_gate, 7, &resumed};
    require(keel_ws_sched_spawn(ws, frozen_sibling_task, &sibling) == KEEL_SPAWN_OK,
            "could not spawn frozen sibling");
    eventually([&] { return keel_ws_sched_stack_stats(ws).freeze_count >= 1; },
               "frozen sibling did not freeze");

    PinnedHomeTask pinned;
    keel_completion_init(&pinned.gate);
    pinned.resumed = &resumed;
    require(keel_ws_sched_spawn(ws, pinned_home_task, &pinned) == KEEL_SPAWN_OK,
            "could not spawn pinned home task");
    eventually([&] { return pinned.parked.load(std::memory_order_acquire); },
               "pinned home task did not park");

    keel_ws_worker_stats_t before{};
    require(keel_ws_sched_worker_stats(ws, 0, &before), "could not read worker stats");
    keel_completion_signal(&sibling_gate);
    eventually([&] {
        keel_ws_worker_stats_t now{};
        return keel_ws_sched_worker_stats(ws, 0, &now) && now.dispatch_count > before.dispatch_count;
    }, "worker did not attempt the woken frozen sibling");
    keel_ws_worker_stats_t baseline{};
    require(keel_ws_sched_worker_stats(ws, 0, &baseline), "could not read worker stats");
    std::this_thread::sleep_for(200ms);
    keel_ws_worker_stats_t after{};
    require(keel_ws_sched_worker_stats(ws, 0, &after), "could not read worker stats");
    require(after.dispatch_count - baseline.dispatch_count < 100,
            "worker spun on an unthawable frozen sibling");

    keel_completion_signal(&pinned.gate);
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 10 * second_ns),
            "pinned home and frozen sibling did not drain");
    require(resumed.load(std::memory_order_relaxed) == 2,
            "pinned home task or frozen sibling did not complete");
    check_drained(keel_ws_sched_stats(ws), 2);
    keel_ws_sched_destroy(ws);
}

void pump_until(keel_local_sched_t* local, std::function<bool()> predicate, const char* message,
                std::chrono::seconds limit = 10s) {
    auto deadline = std::chrono::steady_clock::now() + limit;
    while (!predicate()) {
        require(std::chrono::steady_clock::now() < deadline, message);
        (void)keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 5'000'000);
    }
}

void test_frozen_sibling_waits_for_pinned_home_local() {
    auto* local = keel_local_sched_create(0);
    require(local != nullptr, "could not create local pinned-home scheduler");
    keel_local_sched_set_freeze(local, true);
    keel_completion_t sibling_gate;
    keel_completion_init(&sibling_gate);
    std::atomic<unsigned> resumed{0};
    FrozenSibling sibling{&sibling_gate, 9, &resumed};
    require(keel_local_sched_spawn(local, frozen_sibling_task, &sibling) == KEEL_SPAWN_OK,
            "could not spawn local frozen sibling");
    pump_until(local, [&] { return keel_local_sched_stack_stats(local).freeze_count >= 1; },
               "local frozen sibling did not freeze");

    PinnedHomeTask pinned;
    keel_completion_init(&pinned.gate);
    pinned.resumed = &resumed;
    require(keel_local_sched_spawn(local, pinned_home_task, &pinned) == KEEL_SPAWN_OK,
            "could not spawn local pinned home task");
    pump_until(local, [&] { return pinned.parked.load(std::memory_order_acquire); },
               "local pinned home task did not park");

    keel_completion_signal(&sibling_gate);
#if !defined(_WIN32)
    rusage before{};
    rusage after{};
    require(getrusage(RUSAGE_SELF, &before) == 0, "could not read CPU time");
    (void)keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 200'000'000);
    require(getrusage(RUSAGE_SELF, &after) == 0, "could not read CPU time");
    auto cpu_ms = [](const rusage& usage) {
        return (usage.ru_utime.tv_sec + usage.ru_stime.tv_sec) * 1000.0 +
               (usage.ru_utime.tv_usec + usage.ru_stime.tv_usec) / 1000.0;
    };
    require(cpu_ms(after) - cpu_ms(before) < 80.0,
            "local scheduler spun on an unthawable frozen sibling");
#else
    (void)keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 200'000'000);
#endif

    keel_completion_signal(&pinned.gate);
    require(keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 10 * second_ns),
            "local pinned home and frozen sibling did not drain");
    require(resumed.load(std::memory_order_relaxed) == 2,
            "local pinned home task or frozen sibling did not complete");
    check_drained(keel_local_sched_stats(local), 2);
    keel_local_sched_destroy(local);
}

constexpr unsigned yield_pairs = 2;
constexpr unsigned yield_rounds = 50;

struct YieldPingPong {
    keel_mpmc_chan_t* ping = nullptr;
    keel_mpmc_chan_t* pong = nullptr;
    bool initiator = false;
    std::atomic<unsigned>* done = nullptr;
};

void yield_pingpong_task(void* arg) {
    auto& task = *static_cast<YieldPingPong*>(arg);
    uint64_t seed = UINT64_C(0x7373000000000000) ^ (task.initiator ? 1u : 2u);
    volatile uint64_t locals[8];
    for (unsigned i = 0; i < 8; ++i) locals[i] = seed ^ i;
    auto check_locals = [&] {
        for (unsigned i = 0; i < 8; ++i) {
            require(locals[i] == (seed ^ i), "yielded task lost a non-trivial stack local");
        }
    };
    uint64_t deadline = keel_monotonic_now_ns() + 10 * second_ns;
    for (unsigned i = 0; i < yield_rounds; ++i) {
        if (task.initiator) {
            keel_coro_yield();
            check_locals();
            require(keel_mpmc_chan_send_wait(task.ping, static_cast<int64_t>(i + 1), nullptr,
                                             static_cast<int64_t>(deadline)) == KEEL_WAIT_OK,
                    "yield initiator send failed");
            int64_t value = 0;
            require(keel_mpmc_chan_recv_wait(task.pong, &value, nullptr,
                                             static_cast<int64_t>(deadline)) == KEEL_WAIT_OK &&
                        value == static_cast<int64_t>(i + 1),
                    "yield initiator receive failed");
        } else {
            int64_t value = 0;
            require(keel_mpmc_chan_recv_wait(task.ping, &value, nullptr,
                                             static_cast<int64_t>(deadline)) == KEEL_WAIT_OK &&
                        value == static_cast<int64_t>(i + 1),
                    "yield responder receive failed");
            keel_coro_yield();
            check_locals();
            require(keel_mpmc_chan_send_wait(task.pong, value, nullptr,
                                             static_cast<int64_t>(deadline)) == KEEL_WAIT_OK,
                    "yield responder send failed");
        }
        check_locals();
    }
    task.done->fetch_add(1, std::memory_order_relaxed);
}

void test_freeze_yield_channel_race() {
    auto* ws = keel_ws_sched_create(1, 0);
    require(ws != nullptr, "could not create yield-race scheduler");
    keel_ws_sched_set_freeze(ws, true);
    std::array<YieldPingPong, yield_pairs * 2> tasks{};
    std::array<keel_mpmc_chan_t*, yield_pairs> ping{};
    std::array<keel_mpmc_chan_t*, yield_pairs> pong{};
    std::atomic<unsigned> done{0};
    for (unsigned i = 0; i < yield_pairs; ++i) {
        ping[i] = keel_mpmc_chan_create(0);
        pong[i] = keel_mpmc_chan_create(0);
        require(ping[i] && pong[i], "could not create yield-race channels");
        tasks[i * 2] = YieldPingPong{ping[i], pong[i], true, &done};
        tasks[i * 2 + 1] = YieldPingPong{ping[i], pong[i], false, &done};
        require(keel_ws_sched_spawn(ws, yield_pingpong_task, &tasks[i * 2]) == KEEL_SPAWN_OK &&
                    keel_ws_sched_spawn(ws, yield_pingpong_task, &tasks[i * 2 + 1]) ==
                        KEEL_SPAWN_OK,
                "could not spawn yield-race tasks");
    }
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 30 * second_ns) &&
                done.load(std::memory_order_relaxed) == yield_pairs * 2,
            "yield-race tasks did not drain without corruption");
    check_drained(keel_ws_sched_stats(ws), yield_pairs * 2);
    keel_ws_sched_destroy(ws);
    for (unsigned i = 0; i < yield_pairs; ++i) {
        keel_mpmc_chan_destroy(ping[i]);
        keel_mpmc_chan_destroy(pong[i]);
    }
}

struct StackOffloadCall {
    std::binary_semaphore* release = nullptr;
    volatile uint64_t sentinel = 0;
    volatile int64_t result = 0;
};

int64_t stack_offload_probe(void* arg) {
    auto& call = *static_cast<StackOffloadCall*>(arg);
    require(!keel_current_carrier().hooks->is_coro, "offload probe ran on a virtual thread");
    if (call.release) require(call.release->try_acquire_for(10s), "offload probe was not released");
    call.result = 42;
    return 42;
}

struct OffloadFreezeTask {
    keel_offload_pool_t* pool = nullptr;
    std::binary_semaphore* release = nullptr;
    std::atomic<bool> parked{false};
    std::atomic<bool> done{false};
};

void offload_freeze_task(void* arg) {
    auto& task = *static_cast<OffloadFreezeTask*>(arg);
    StackOffloadCall call;
    call.release = task.release;
    call.sentinel = UINT64_C(0x1919000000000000);
    keel_carrier_set_switch_observer(mark_carrier_park, &task.parked);
    int64_t result = -1;
    keel_io_err_t status =
        keel_offload_pool_run(task.pool, stack_offload_probe, &call, nullptr, &result);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    require(status == KEEL_IO_OK && result == 42 && call.result == 42 &&
                call.sentinel == UINT64_C(0x1919000000000000),
            "offloaded stack publication was corrupted or lost");
    task.done.store(true, std::memory_order_release);
}

void test_offload_pin_in_freeze_mode() {
    auto* pool = keel_offload_pool_create(1, 1);
    auto* ws = keel_ws_sched_create(1, 0);
    require(pool && ws, "could not create offload freeze fixture");
    keel_ws_sched_set_freeze(ws, true);
    keel_completion_t sibling_gate;
    keel_completion_init(&sibling_gate);
    std::atomic<unsigned> resumed{0};
    std::array<FrozenSibling, 2> siblings{{
        {&sibling_gate, 1, &resumed},
        {&sibling_gate, 2, &resumed},
    }};
    for (auto& sibling : siblings) {
        require(keel_ws_sched_spawn(ws, frozen_sibling_task, &sibling) == KEEL_SPAWN_OK,
                "could not spawn offload sibling");
    }
    eventually([&] { return keel_ws_sched_stack_stats(ws).freeze_count >= siblings.size(); },
               "offload siblings did not freeze");

    std::binary_semaphore release{0};
    OffloadFreezeTask task{pool, &release, {}, {}};
    require(keel_ws_sched_spawn(ws, offload_freeze_task, &task) == KEEL_SPAWN_OK,
            "could not spawn offload caller");
    eventually([&] { return task.parked.load(std::memory_order_acquire); },
               "offload caller did not park");
    require(keel_ws_sched_stack_stats(ws).freeze_count == siblings.size(),
            "pinned offload caller was frozen and published its stack");

    release.release();
    eventually([&] { return task.done.load(std::memory_order_acquire); },
               "offload caller did not complete");
    keel_completion_signal(&sibling_gate);
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 10 * second_ns),
            "offload freeze fixture did not drain");
    require(resumed.load(std::memory_order_relaxed) == siblings.size(),
            "frozen offload siblings did not complete");
    check_drained(keel_ws_sched_stats(ws), siblings.size() + 1);
    keel_ws_sched_destroy(ws);
    keel_offload_pool_destroy(pool);
}

constexpr unsigned local_freeze_tasks = 1000;

void local_freeze_task(void* arg) {
    auto& task = *static_cast<FreezeTask*>(arg);
    volatile uint64_t local = UINT64_C(0x1234000000000000) ^ task.index;
    volatile uint64_t* local_ptr = &local;
    require(keel_completion_wait(task.gate, nullptr, 0) == KEEL_WAIT_OK,
            "local frozen task did not observe completion");
    require(*local_ptr == (UINT64_C(0x1234000000000000) ^ task.index),
            "local frozen stack local was corrupted");
    task.resumed->fetch_add(1, std::memory_order_relaxed);
}

void test_local_freeze_scale() {
    auto* local = keel_local_sched_create(0);
    require(local != nullptr, "could not create local freeze scheduler");
    keel_local_sched_set_freeze(local, true);
    keel_completion_t gate;
    keel_completion_init(&gate);
    std::vector<FreezeTask> tasks(local_freeze_tasks);
    std::atomic<unsigned> resumed{0};
    for (unsigned i = 0; i < local_freeze_tasks; ++i) {
        tasks[i] = FreezeTask{&gate, i, &resumed};
        require(keel_local_sched_spawn(local, local_freeze_task, &tasks[i]) == KEEL_SPAWN_OK,
                "could not spawn local freeze task");
    }
    auto limit = std::chrono::steady_clock::now() + 20s;
    while (keel_local_sched_stack_stats(local).freeze_count < local_freeze_tasks) {
        require(std::chrono::steady_clock::now() < limit, "local tasks did not freeze on park");
        (void)keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 10'000'000);
    }
    auto frozen = keel_local_sched_stack_stats(local);
    require(frozen.freeze_count == local_freeze_tasks && frozen.frozen_live == local_freeze_tasks,
            "local tasks did not freeze on the shared home stack");
    require(frozen.live_stacks == 1, "local freeze mode did not share a single execution stack");
    keel_completion_signal(&gate);
    require(keel_local_sched_wait_idle(local, keel_monotonic_now_ns() + 20 * second_ns) &&
                resumed.load(std::memory_order_relaxed) == local_freeze_tasks,
            "local frozen tasks did not thaw and drain");
    auto drained = keel_local_sched_stack_stats(local);
    require(drained.thaw_count == local_freeze_tasks && drained.frozen_live == 0,
            "local thaw accounting was incomplete");
    check_drained(keel_local_sched_stats(local), local_freeze_tasks);
    keel_local_sched_destroy(local);
}

constexpr unsigned channel_freeze_tasks = 500;

struct ChannelFreezeTask {
    keel_mpmc_chan_t* channel;
    uint64_t index;
    std::atomic<unsigned>* resumed;
};

void channel_freeze_task(void* arg) {
    auto& task = *static_cast<ChannelFreezeTask*>(arg);
    volatile uint64_t local = UINT64_C(0x0f0f000000000000) ^ task.index;
    volatile uint64_t* local_ptr = &local;
    int64_t received = -1;
    require(keel_mpmc_chan_recv_wait(task.channel, &received, nullptr, 0) == KEEL_WAIT_OK,
            "channel frozen task did not receive");
    require(received >= 1 && received <= static_cast<int64_t>(channel_freeze_tasks),
            "channel frozen task received an out-of-range value");
    require(*local_ptr == (UINT64_C(0x0f0f000000000000) ^ task.index),
            "channel frozen task lost its stack local across thaw");
    task.resumed->fetch_add(1, std::memory_order_relaxed);
}

void test_channel_freeze() {
    keel_mpmc_chan_t* channel = keel_mpmc_chan_create(channel_freeze_tasks);
    require(channel != nullptr, "could not create frozen channel");
    auto* ws = keel_ws_sched_create(4, 0);
    require(ws != nullptr, "could not create channel freeze scheduler");
    keel_ws_sched_set_freeze(ws, true);
    std::vector<ChannelFreezeTask> tasks(channel_freeze_tasks);
    std::atomic<unsigned> resumed{0};
    for (unsigned i = 0; i < channel_freeze_tasks; ++i) {
        tasks[i] = ChannelFreezeTask{channel, i, &resumed};
        require(keel_ws_sched_spawn(ws, channel_freeze_task, &tasks[i]) == KEEL_SPAWN_OK,
                "could not spawn channel freeze task");
    }
    auto limit = std::chrono::steady_clock::now() + 30s;
    while (keel_ws_sched_stack_stats(ws).freeze_count < channel_freeze_tasks) {
        require(std::chrono::steady_clock::now() < limit, "channel tasks did not freeze on park");
        std::this_thread::yield();
    }
    for (unsigned i = 0; i < channel_freeze_tasks; ++i) {
        require(keel_mpmc_chan_try_send(channel, static_cast<int64_t>(i + 1)),
                "frozen channel rejected a buffered send");
    }
    require(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 30 * second_ns) &&
                resumed.load(std::memory_order_relaxed) == channel_freeze_tasks,
            "channel frozen tasks did not thaw and drain");
    check_drained(keel_ws_sched_stats(ws), channel_freeze_tasks);
    keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(channel);
}

struct ChaosRun {
    keel_sim_chaos_t control{};
    keel_local_sched_t* scheduler{};
    keel_mutex_t lock{};
    size_t lock_acquisitions{};
    size_t lock_contentions{};
    size_t random_cancels{};
    size_t quota_traps{};
    size_t budget_traps{};
    size_t children_done{};
    bool scope_waiting{};
};

constexpr size_t chaos_children = 6;

struct ChaosTask {
    ChaosRun* run;
    uint64_t id;
    bool scope_waiter;
};

struct ChaosCleanup {
    ChaosTask* task;
    bool inject_fault;
    std::array<unsigned, 4> order{};
    size_t count{};
};

struct ChaosCleanupEntry {
    ChaosCleanup* audit;
    unsigned id;
};

void chaos_cleanup(void* arg, keel_cleanup_reason_t reason) {
    auto& entry = *static_cast<ChaosCleanupEntry*>(arg);
    auto& audit = *entry.audit;
    auto& control = audit.task->run->control;
    keel_sim_chaos_observe(&control, KEEL_SIM_CHAOS_TRACE, audit.task->id,
                           (entry.id << 8) | static_cast<unsigned>(reason));
    if (audit.count < audit.order.size()) {
        audit.order[audit.count] = (entry.id << 8) | static_cast<unsigned>(reason);
    }
    ++audit.count;
}

int64_t chaos_isolated_body(void* arg) {
    auto& audit = *static_cast<ChaosCleanup*>(arg);
    auto* mark = keel_cleanup_top();
    keel_cleanup_node_t nodes[4];
    ChaosCleanupEntry entries[] = {{&audit, 1}, {&audit, 2}, {&audit, 3}, {&audit, 4}};
    keel_cleanup_push(&nodes[0], KEEL_CLEANUP_KIND_DEFER, chaos_cleanup, &entries[0]);
    keel_cleanup_push(&nodes[1], KEEL_CLEANUP_KIND_ERRDEFER, chaos_cleanup, &entries[1]);
    keel_cleanup_push(&nodes[2], KEEL_CLEANUP_KIND_USING, chaos_cleanup, &entries[2]);
    keel_cleanup_push(&nodes[3], KEEL_CLEANUP_KIND_USING, chaos_cleanup, &entries[3]);
    keel_cleanup_disarm(&nodes[3]);
    keel_sim_chaos_checkpoint(KEEL_SIM_CHAOS_YIELD_POINT);
    if (audit.inject_fault) keel_sim_chaos_checkpoint(KEEL_SIM_CHAOS_QUOTA_POINT);
    keel_cleanup_unwind_to(mark, KEEL_CLEANUP_NORMAL);
    return 42;
}

void chaos_check_cleanup(ChaosTask& task, bool inject_fault) {
    auto& run = *task.run;
    ChaosCleanup audit{&task, inject_fault};
    auto* mark = keel_cleanup_top();
    keel_trap_info_t trap{};
    int64_t result = 0;
    const bool normal = keel_rt_isolate_call(chaos_isolated_body, &audit, nullptr, nullptr, &result, &trap);
    const auto reason = static_cast<unsigned>(normal ? KEEL_CLEANUP_NORMAL : KEEL_CLEANUP_TRAP);
    const std::array<unsigned, 4> expected{
        (3u << 8) | reason, ((normal ? 1u : 2u) << 8) | reason,
        normal ? 0u : (1u << 8) | reason, 0u,
    };
    if (audit.count != (normal ? 2u : 3u) || audit.order != expected || keel_cleanup_top() != mark) {
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_CLEANUP_MISMATCH, task.id, audit.count);
    }
    if (normal) {
        require(result == 42, "chaos normal isolate returned the wrong value");
    } else {
        require(inject_fault && trap.kind == KEEL_TRAP_KIND_QUOTA_EXCEEDED,
                "chaos fault escaped its typed isolation boundary");
        std::string_view message(trap.message);
        if (message == "simulation quota exceeded") ++run.quota_traps;
        else if (message == "simulation budget exhausted") ++run.budget_traps;
        else require(false, "unexpected chaos trap diagnostic");
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_TRAP_ISOLATED, task.id, trap.kind);
    }
}

bool chaos_interruptible_wait(ChaosRun& run, bool prewake) {
    auto waker = keel_coro_arm_waker();
    require(waker.target, "chaos task could not arm a wait");
    if (prewake) keel_waker_wake(waker);
    else run.scope_waiting = true;
    bool woke = keel_coro_park_interruptible(waker, 0);
    keel_coro_disarm_waker(waker);
    keel_waker_release(waker);
    return woke;
}

void* chaos_native_call(void* arg) {
    auto& task = *static_cast<ChaosTask*>(arg);
    if (keel_coro_current_stack_limit() || keel_carrier_on_coro_stack()) {
        keel_sim_chaos_observe(&task.run->control, KEEL_SIM_CHAOS_DMA_OR_STACK_VIOLATION, task.id, 0);
    }
    keel_sim_chaos_observe(&task.run->control, KEEL_SIM_CHAOS_TRACE, task.id, 0x400);
    return arg;
}

int chaos_child(keel_cancel_state_t*, void* arg, int64_t*) {
    auto& task = *static_cast<ChaosTask*>(arg);
    auto& run = *task.run;
    const auto limit = keel_coro_current_stack_limit();
    const uint64_t expected_canary = UINT64_C(0x4aa5feedcc99) ^ task.id;
    volatile uint64_t canary = expected_canary;
    keel_coro_stack_check(512);
    chaos_check_cleanup(task, false);
    chaos_check_cleanup(task, true);

    auto prev_shield = keel_cancel_shield_enter(2 * second_ns);
    if (run.lock.locked.load()) {
        ++run.lock_contentions;
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_TRACE, task.id, 0x500);
    }
    require(keel_mutex_lock(&run.lock), "chaos task could not acquire cooperative lock");
    ++run.lock_acquisitions;
    keel_sim_chaos_checkpoint(KEEL_SIM_CHAOS_LOCK_POINT);
    keel_mutex_unlock(&run.lock);
    keel_cancel_shield_leave(prev_shield);
    if (keel_current_frame()->shared_write_lock_depth) {
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_DIRTY_LOCK, task.id, 0);
    }

    if (task.scope_waiter) {
        require(!keel_task_is_canceled() && !chaos_interruptible_wait(run, false) && keel_task_is_canceled(),
                "scope unwind did not wake its parked sticky-canceled child");
    } else {
        bool was_canceled = keel_task_is_canceled();
        keel_sim_chaos_checkpoint(KEEL_SIM_CHAOS_CANCEL_POINT);
        run.random_cancels += !was_canceled && keel_task_is_canceled();
    }
    if (keel_task_is_canceled()) {
        require(!chaos_interruptible_wait(run, true), "canceled wait ignored sticky cancellation");
        prev_shield = keel_cancel_shield_enter(2 * second_ns);
        require(!keel_task_is_canceled() && chaos_interruptible_wait(run, true),
                "cancel shield did not permit a prewoken wait");
        keel_cancel_shield_leave(prev_shield);
        require(keel_task_is_canceled() && !chaos_interruptible_wait(run, true),
                "cancel shield erased sticky cancellation");
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_CANCEL_DELIVERED, task.id, 0);
    }

    if (keel_systemstack_call(chaos_native_call, &task) != &task || canary != expected_canary ||
        keel_coro_current_stack_limit() != limit) {
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_DMA_OR_STACK_VIOLATION, task.id, 1);
    }
#if !defined(_WIN32)
    auto* slot = keel_exec_stack(keel_task_current_exec());
    auto base = reinterpret_cast<uintptr_t>(keel_stack_usable_low(slot));
    if (limit != base + KEEL_CORO_GUARD_SIZE) {
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_DMA_OR_STACK_VIOLATION, task.id, 2);
    }
#endif
    ++run.children_done;
    return 0;
}

int64_t chaos_parent_body(void* arg) {
    auto& run = *static_cast<ChaosRun*>(arg);
    keel_task_scope_guard_t guard;
    require(keel_task_scope_guard_enter_local(&guard, run.scheduler, 0), "chaos TaskScope enter failed");
    ChaosTask children[chaos_children];
    for (size_t i = 0; i < chaos_children; ++i) {
        children[i] = {&run, i + 1, i == 0};
        require(keel_task_scope_guard_spawn(&guard, chaos_child, &children[i]) == KEEL_SPAWN_OK,
                "chaos TaskScope spawn failed");
    }
    while (!run.scope_waiting) keel_coro_yield();
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "drain chaos TaskScope during unwind");
    return 0;
}

void chaos_parent(void* arg) {
    auto& run = *static_cast<ChaosRun*>(arg);
    keel_trap_info_t trap{};
    require(!keel_rt_isolate_call(chaos_parent_body, arg, nullptr, nullptr, nullptr, &trap) &&
                trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC,
            "chaos TaskScope trap did not isolate");
    if (run.children_done != chaos_children || keel_cleanup_top()) {
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_CLEANUP_MISMATCH, 0, run.children_done);
    }
    keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_TRAP_ISOLATED, 0, trap.kind);
}

struct ChaosReplay {
    std::vector<std::array<uint64_t, 3>> events;
    std::array<uint64_t, 7> totals;
};

void save_chaos_event(void* arg, uint64_t event, uint64_t subject, uint64_t detail) {
    auto& replay = *static_cast<ChaosReplay*>(arg);
    replay.events.push_back({event, subject, detail});
}

ChaosReplay run_chaos_seed(uint64_t seed) {
    ChaosRun run;
    ChaosReplay replay{};
    replay.events.reserve(256);
    keel_mutex_init(&run.lock);
    keel_sim_chaos_init(&run.control, seed);
    run.control.on_event = save_chaos_event;
    run.control.on_event_arg = &replay;
    run.control.yield_jitter_ppm = 350'000;
    run.control.cancel_ppm = 400'000;
    run.control.quota_trap_ppm = 250'000;
    run.control.budget_trap_ppm = 200'000;
    run.control.lock_contention_ppm = 650'000;
    run.scheduler = keel_local_sched_create(0);
    require(keel_sim_chaos_attach(run.scheduler, &run.control) &&
                keel_local_sched_spawn(run.scheduler, chaos_parent, &run) == KEEL_SPAWN_OK,
            "could not start seeded scheduler");
    require(keel_local_sched_wait_idle(run.scheduler, keel_monotonic_now_ns() + 5 * second_ns),
            "seeded scheduler did not drain");
    check_drained(keel_local_sched_stats(run.scheduler), 1 + chaos_children);
    if (run.lock.locked.load() || run.lock.poisoned.load() || run.lock.cleanup.armed) {
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_DIRTY_LOCK, 0, 0);
    }
#if !defined(_WIN32)
    auto slabs = keel_local_sched_slab_stats(run.scheduler);
    if (slabs.stack_size != KEEL_CORO_SLAB_SMALL_STACK_SIZE ||
        !slabs.slab_count || slabs.active_stacks) {
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_DMA_OR_STACK_VIOLATION, 0, 0);
    }
#endif
    require(run.lock_acquisitions == chaos_children && !run.control.leaked_tasks &&
                !run.control.dirty_locks && !run.control.cleanup_mismatches &&
                !run.control.dma_or_stack_violations && run.control.cancels_delivered > 0 &&
                run.control.traps_isolated == 1 + run.quota_traps + run.budget_traps,
            "seeded scheduler reported an invariant violation");
    keel_local_sched_destroy(run.scheduler);
    replay.totals = {keel_sim_chaos_replay_hash(&run.control), run.control.dispatches,
                     run.control.cancels_delivered, run.random_cancels,
                     run.quota_traps, run.budget_traps, run.lock_contentions};
    return replay;
}

void test_sim_chaos_replay() {
#if !defined(_WIN32)
    require(keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_SMALL_STACK_SIZE),
            "could not enable slab stacks for chaos");
#endif
    std::array<uint64_t, 4> coverage{};
    for (uint64_t seed = 1; seed <= 1000; ++seed) {
        const auto first = run_chaos_seed(seed);
        const auto replay = run_chaos_seed(seed);
        bool matched = first.totals == replay.totals && first.events == replay.events;
        if (!matched) std::fprintf(stderr, "chaos replay diverged at seed %llu\n",
                                   static_cast<unsigned long long>(seed));
        require(matched, "chaos transcript or counters differed on replay");
        for (size_t i = 0; i < coverage.size(); ++i) coverage[i] += first.totals[i + 3];
    }
    require(std::all_of(coverage.begin(), coverage.end(), [](auto count) { return count > 0; }),
            "chaos seeds missed a cancellation, quota, budget, or lock interleaving");
    require(keel_coro_set_slab_stack_size(0), "could not restore stack configuration");
}

constexpr uint64_t shrink_invariant = 71, shrink_site = 902, shrink_task = 7;

struct ShrinkReplay {
    size_t calls = 0;
    size_t invalid = 0;
    size_t wrong_site = 0;
};

bool replay_shrink_workload(const keel_sim_decision_log_t* log, void* ctx, keel_sim_replay_outcome_t* outcome) {
    auto& stats = *static_cast<ShrinkReplay*>(ctx);
    ++stats.calls;
    require(log->transcript_hash == keel_sim_decision_log_hash(log), "every replay sees a consistent transcript hash");
    keel_sim_universe_t universe;
    keel_sim_universe_init(&universe, 71, 0);
    keel_sim_spawn_node(&universe, nullptr);
    const auto peer = keel_sim_spawn_node(&universe, nullptr).node_id;
    uint64_t steps = 0, lock = 0, quota = 0;
    bool cancelled = false, trigger = false, legal = true;
    for (size_t i = 0; i < log->count; ++i) {
        const auto& d = log->decisions[i];
        switch (d.kind) {
        case KEEL_SIM_STEP_TASK: steps += d.value; break;
        case KEEL_SIM_INJECT_LOCK_CONTEND: lock = d.value; break;
        case KEEL_SIM_INJECT_QUOTA_TRAP:
            legal &= lock >= 2;
            quota = d.value;
            break;
        case KEEL_SIM_INJECT_CANCEL: cancelled = true; break;
        case KEEL_SIM_NODE_CRASH: keel_sim_crash_node(&universe, peer); break;
        case KEEL_SIM_NODE_REBOOT: legal &= keel_sim_reboot_node(&universe, peer); break;
        case KEEL_SIM_PAYLOAD_BYTES:
            trigger = std::find(d.payload, d.payload + d.payload_len, 0xa5) != d.payload + d.payload_len;
            break;
        case KEEL_SIM_YIELD_JITTER:
        case KEEL_SIM_CLOCK_ADVANCE:
            break;
        default: legal = false; break;
        }
    }
    if (steps >= 4 && quota >= 3 && trigger) {
        *outcome = {true, shrink_invariant, cancelled ? shrink_site : shrink_site + 1};
        if (legal && !cancelled) ++stats.wrong_site;
    }
    if (!legal) ++stats.invalid;
    return legal;
}

void test_decision_log_shrinking() {
    keel_sim_decision_log_t initial;
    keel_sim_decision_log_init(&initial);
    auto push = [&](uint32_t kind, uint64_t subject, uint64_t value) {
        require(keel_sim_decision_log_push(&initial, {kind, 0, subject, value, {}}), "append chaos decision");
    };
    for (uint64_t i = 1; i <= 90; ++i) {
        push(KEEL_SIM_STEP_TASK, shrink_task, 1);
        push(KEEL_SIM_YIELD_JITTER, shrink_task, i);
    }
    for (uint64_t i = 1; i <= 14; ++i) push(KEEL_SIM_CLOCK_ADVANCE, 0, i * 100);
    push(KEEL_SIM_INJECT_LOCK_CONTEND, shrink_task, 200);
    push(KEEL_SIM_INJECT_QUOTA_TRAP, shrink_task, 150);
    push(KEEL_SIM_INJECT_CANCEL, shrink_task, 0);
    push(KEEL_SIM_NODE_CRASH, 1, 0);
    push(KEEL_SIM_NODE_REBOOT, 1, 0);
    require(keel_sim_decision_log_push(&initial, {KEEL_SIM_PAYLOAD_BYTES, 8, shrink_task, 0,
                                               {1, 2, 3, 4, 5, 0xa5, 6, 7}}) &&
                initial.count == 200, "construct a 200-step counterexample");
    require(!keel_sim_decision_log_push(&initial, {KEEL_SIM_STEP_TASK, 0, shrink_task, 0, {}}) &&
                !keel_sim_decision_log_push(&initial, {KEEL_SIM_PAYLOAD_BYTES, 17, shrink_task, 0, {}}),
            "reject malformed decisions");
    const auto initial_hash = initial.transcript_hash;
    keel_sim_shrink_result_t result{};
    ShrinkReplay stats;
    require(keel_sim_shrink_decisions(&initial, replay_shrink_workload, &stats, shrink_invariant, shrink_site, &result) &&
                result.replay_verified && result.original_steps == 200 && result.shrunk_steps == 5 &&
                result.candidates_tested + 2 == stats.calls && stats.invalid && stats.wrong_site,
            "shrink the chaos log while rejecting illegal schedules and other failure sites");
    const auto& log = result.log;
    require(initial.count == 200 && initial.transcript_hash == initial_hash &&
                result.transcript_hash == log.transcript_hash &&
                log.decisions[0].kind == KEEL_SIM_STEP_TASK && log.decisions[0].value == 4 &&
                log.decisions[1].kind == KEEL_SIM_INJECT_LOCK_CONTEND && log.decisions[1].value == 2 &&
                log.decisions[2].kind == KEEL_SIM_INJECT_QUOTA_TRAP && log.decisions[2].value == 3 &&
                log.decisions[3].kind == KEEL_SIM_INJECT_CANCEL &&
                log.decisions[4].kind == KEEL_SIM_PAYLOAD_BYTES && log.decisions[4].payload_len == 1 &&
                log.decisions[4].payload[0] == 0xa5, "minimize quanta, fault magnitudes, and the triggering payload");

    for (size_t i = 0; i < 100; ++i) {
        keel_sim_replay_outcome_t outcome{};
        require(replay_shrink_workload(&log, &stats, &outcome) && outcome.failed &&
                    outcome.invariant_id == shrink_invariant && outcome.fail_site == shrink_site,
                "every fresh replay reproduces the exact original failure");
    }
    keel_sim_shrink_result_t repeated{};
    require(keel_sim_shrink_decisions(&initial, replay_shrink_workload, &stats, shrink_invariant, shrink_site, &repeated) &&
                repeated.transcript_hash == result.transcript_hash && repeated.candidates_tested == result.candidates_tested,
            "shrink order and transcript hash are deterministic");
    auto len = keel_sim_decision_log_format_json(&log, nullptr, 0);
    std::string json(len + 1, '\0');
    require(keel_sim_decision_log_format_json(&log, json.data(), json.size()) == len &&
                json.contains("\"schema_version\":1") && json.contains("\"build_id\":") &&
                json.contains("\"hash_verified\":true") && json.contains("\"payload_hex\":\"a5\""),
            "JSON carries a complete and verified payload transcript");
    std::printf("DST: %zu -> %zu steps, %zu candidates, hash=%016llx, exact replay=100/100\n",
                result.original_steps, result.shrunk_steps, result.candidates_tested,
                static_cast<unsigned long long>(result.transcript_hash));

    auto tampered = initial;
    tampered.decisions[0].value = 2;
    auto calls = stats.calls;
    require(!keel_sim_shrink_decisions(&tampered, replay_shrink_workload, &stats, shrink_invariant, shrink_site, &repeated) &&
                stats.calls == calls, "reject a modified transcript before replay");
    for (auto i = tampered.count; i < KEEL_SIM_DECISION_LOG_CAP; ++i)
        require(keel_sim_decision_log_push(&tampered, {KEEL_SIM_CLOCK_ADVANCE, 0, 0, 1, {}}), "fill the bounded log");
    require(!keel_sim_decision_log_push(&tampered, {KEEL_SIM_CLOCK_ADVANCE, 0, 0, 1, {}}) &&
                tampered.count == KEEL_SIM_DECISION_LOG_CAP && tampered.dropped_count == 1,
            "retaining a bounded log records overflow");
    tampered.transcript_hash = keel_sim_decision_log_hash(&tampered);
    require(!keel_sim_shrink_decisions(&tampered, replay_shrink_workload, &stats, shrink_invariant, shrink_site, &repeated) &&
                stats.calls == calls, "reject a truncated transcript with a valid prefix hash");
    require(!keel_sim_shrink_decisions(&initial, replay_shrink_workload, &stats, shrink_invariant + 1, shrink_site, &repeated) &&
                stats.calls == calls + 1 && !repeated.replay_verified, "reject an incorrect invariant at baseline");

    keel_sim_decision_log_init(&tampered);
    size_t unstable_calls = 0;
    auto unstable = [](const keel_sim_decision_log_t*, void* ctx, keel_sim_replay_outcome_t* outcome) {
        auto& calls = *static_cast<size_t*>(ctx);
        *outcome = {true, shrink_invariant, shrink_site + calls++};
        return true;
    };
    require(!keel_sim_shrink_decisions(&tampered, unstable, &unstable_calls, shrink_invariant, shrink_site, &repeated) &&
                unstable_calls == 2 && !repeated.replay_verified, "final verification detects replay drift");
}

void test_shrink_revisits_faults_after_reducing_steps() {
    keel_sim_decision_log_t initial{};
    keel_sim_decision_log_init(&initial);
    require(keel_sim_decision_log_push(&initial, {KEEL_SIM_INJECT_CANCEL, 0, shrink_task, 0, {}}) &&
                keel_sim_decision_log_push(&initial, {KEEL_SIM_STEP_TASK, 0, shrink_task, 2, {}}),
            "log a cancel followed by a two-quanta step");
    auto replay = +[](const keel_sim_decision_log_t* log, void*, keel_sim_replay_outcome_t* outcome) {
        if (!log->count || log->count > 2) return false;
        const auto& step = log->decisions[log->count - 1];
        if (step.kind != KEEL_SIM_STEP_TASK || step.subject != shrink_task) return false;
        const bool cancelled = log->count == 2 && log->decisions[0].kind == KEEL_SIM_INJECT_CANCEL;
        *outcome = {cancelled || step.value == 1, shrink_invariant, shrink_site};
        return true;
    };
    keel_sim_shrink_result_t result{};
    require(keel_sim_shrink_decisions(&initial, replay, nullptr, shrink_invariant, shrink_site, &result) &&
                result.replay_verified && result.log.count == 1 &&
                result.log.decisions[0].kind == KEEL_SIM_STEP_TASK && result.log.decisions[0].value == 1,
            "reducing a step to one quantum makes the earlier cancel removable");
}

} // namespace

int main() {
    test_stack_pool();
    test_slab_stack_scale();
    test_systemstack();
    test_sim_chaos_replay();
    test_decision_log_shrinking();
    test_shrink_revisits_faults_after_reducing_steps();
    test_raw_carrier_smoke();
    test_wait_arbitration();
    test_scheduler_deadlines();
    test_deadline_not_starved_by_yield();
    test_recycled_stack_fp_state();
    test_recycled_fiber_lifetime();
    test_concurrent_idle_stack_reclaim();
    test_park_stress();
    test_work_stealing_and_stack_churn();
    test_isolate_migrates_after_park();
    test_local_affinity();
    test_os_manager();
    test_worker_idle_sleep();
    test_ws_pingpong_wake_stress();
    test_wake_vs_destroy();
    test_run_next_fairness();
#if !defined(_WIN32)
    test_below_sp_redzone_boundary();
    test_below_sp_reclaim();
    test_runtime_stack_profiles();
#endif
    if (freeze_supported) {
        test_ws_freeze_scale();
        test_channel_freeze();
        test_pin_freeze_promotion();
        test_frozen_sibling_waits_for_pinned_home_ws();
        test_frozen_sibling_waits_for_pinned_home_local();
        test_freeze_yield_channel_race();
        test_offload_pin_in_freeze_mode();
        test_local_freeze_scale();
    }
}
