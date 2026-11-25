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

} // namespace

int main() {
    test_stack_pool();
    test_raw_carrier_smoke();
}
