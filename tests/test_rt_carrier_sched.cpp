#include "keel/runtime/rt_sync.h"
#include "keel/runtime/rt_internal.h"

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <semaphore>
#include <thread>

#if !defined(_WIN32)
#include <csignal>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace {

using namespace std::chrono_literals;
constexpr uint64_t second_ns = 1'000'000'000;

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

} // namespace

int main() {
    test_stack_pool();
    test_raw_carrier_smoke();
    test_scheduler_deadlines();
}
