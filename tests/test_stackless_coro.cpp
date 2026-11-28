// Tier 4 stackless coroutine tests.
//
// Covers the per-task bump slab, async backtrace records, the scheduler's
// 10k-task sleep/wake path, the switched-resume {resume, destroy} ABI, and an
// end-to-end stackful/stackless parity run of the demo fixture.
#include "keel/codegen/llvm_backend.hpp"
#include "keel/kir/ir.hpp"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_stackless.h"

#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#if !defined(_WIN32)
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace {

namespace fs = std::filesystem;

[[noreturn]] void fail(const std::string& message) {
    std::fprintf(stderr, "stackless test failure: %s\n", message.c_str());
    std::abort();
}

void require(bool condition, const std::string& message) {
    if (!condition) fail(message);
}

void test_completed_poll_slot_ir() {
    using namespace keel::codegen;
    constexpr std::string_view kir = R"KIR(KIR 2
FN once i64
RET (int 42)
ENDFN
ATTR fn once may_suspend
)KIR";
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    KirModuleContracts contracts;
    std::string error, ir;
    const bool parsed = deserialize_kir_module(kir, types, module, error, nullptr, &contracts);
    require(parsed, error);
    const bool emitted = LlvmBackend().emit_llvm_ir(module, ir, error,
                                                   {.opt_level = 0, .contracts = &contracts});
    require(emitted, error);
    const auto start = ir.find("define i32 @keel_sl_fn_once(");
    require(start != std::string::npos, "generated poll function is missing");
    const auto poll = ir.substr(start, ir.find("\n}", start) - start);
    require(poll.find("icmp eq ptr") != std::string::npos &&
            poll.find("label %completed, label %unfinished") != std::string::npos &&
            poll.find("completed:") < poll.find("ret i32 0") &&
            poll.find("store ptr inttoptr (i64 1 to ptr)") != std::string::npos,
            "Ready preserves the result and repolling returns before creating a new frame");
}

std::size_t align16(std::size_t value) {
    return (value + 15u) & ~std::size_t{15};
}

// ── 1. per-task segmented bump slab ─────────────────────────────────────────

void test_slab_bump_growth_and_free() {
    keel_async_slab_t slab{};
    keel_async_slab_init(&slab, 64u * 1024u);

    void* first = keel_async_slab_alloc(&slab, 100);
    void* second = keel_async_slab_alloc(&slab, 300);
    require(first && second, "slab allocation failed");
    require(reinterpret_cast<std::uintptr_t>(second) ==
                reinterpret_cast<std::uintptr_t>(first) + align16(100),
            "second allocation must be an O(1) bump from the first");
    require(slab.live == KEEL_ASYNC_FRAME_INITIAL,
            "the 512 B initial chunk must serve the first two allocations");

    // 112 + 304 bytes are used in the 512 B chunk; a third 304 B allocation
    // must chain a fresh 1 KiB chunk.
    void* third = keel_async_slab_alloc(&slab, 300);
    require(third, "overflow chunk allocation failed");
    require(reinterpret_cast<std::uintptr_t>(third) !=
                reinterpret_cast<std::uintptr_t>(second) + align16(300),
            "chained chunk must not be contiguous with the first");
    require(slab.live == KEEL_ASYNC_FRAME_INITIAL + 1024u,
            "chunk growth must be 512 B -> 1 KiB");

    keel_async_slab_free(&slab, third, 300);
    require(slab.live == KEEL_ASYNC_FRAME_INITIAL,
            "freeing the only allocation in a chunk must release that chunk");
    keel_async_slab_free(&slab, second, 300);
    keel_async_slab_free(&slab, first, 100);
    require(slab.live == KEEL_ASYNC_FRAME_INITIAL,
            "the base chunk is retained after rewinding to zero");
    require(slab.current && slab.current->used == 0,
            "LIFO rewinds must restore the bump pointer to the chunk base");
    require(slab.current->prev == nullptr, "base chunk must not be released");
    keel_async_slab_destroy(&slab);
}

void test_slab_budget_overflow_is_fatal() {
#if !defined(_WIN32)
    keel_async_slab_t slab{};
    keel_async_slab_init(&slab, 600);
    void* base = keel_async_slab_alloc(&slab, 512);
    require(base != nullptr, "base chunk allocation failed");

    const pid_t child = fork();
    require(child >= 0, "fork failed");
    if (child == 0) {
        // Exceeding KEEL_ASYNC_FRAME_LIMIT must go through keel_rt_fatal_trap.
        (void)!freopen("/dev/null", "w", stderr);
        (void)keel_async_slab_alloc(&slab, 200);
        std::_Exit(0);
    }
    int status = 0;
    require(waitpid(child, &status, 0) == child, "waitpid failed");
    require(WIFEXITED(status), "budget overflow must exit, not signal");
    require(WEXITSTATUS(status) == 101, "budget overflow must exit with trap status 101");
    keel_async_slab_destroy(&slab);
#endif
}

// ── 2. async backtrace chain ────────────────────────────────────────────────

struct BacktraceProbe {
    char text[256] = {};
};

void* backtrace_entry(void* arg) {
    auto* probe = static_cast<BacktraceProbe*>(arg);
    keel_async_frame_hdr_t root{};
    keel_async_frame_hdr_t mid{};
    keel_async_frame_hdr_t leaf{};
    keel_async_frame_push(&root, "root", 32);
    keel_async_frame_push(&mid, "mid", 48);
    keel_async_frame_push(&leaf, "leaf", 64);
    keel_async_frame_set_point(&mid, 1);
    keel_async_frame_set_point(&leaf, 2);
    const std::size_t written = keel_async_backtrace_format(probe->text, sizeof(probe->text));
    keel_async_frame_pop(&leaf);
    keel_async_frame_pop(&mid);
    keel_async_frame_pop(&root);
    require(written == std::strlen("leaf@suspend#2 -> mid@suspend#1 -> root"),
            "backtrace length mismatch");
    return nullptr;
}

void test_async_backtrace_chain() {
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != nullptr, "local scheduler creation failed");
    BacktraceProbe probe{};
    require(keel_sl_sched_spawn(sched, backtrace_entry, &probe) == KEEL_SPAWN_OK,
            "backtrace task spawn failed");
    require(keel_sl_sched_wait_idle(sched, 0) == 1, "backtrace task did not drain");
    require(std::strcmp(probe.text, "leaf@suspend#2 -> mid@suspend#1 -> root") == 0,
            std::string("unexpected backtrace: ") + probe.text);
    keel_sl_sched_destroy(sched);
}

// ── 3. stackless channel waits ──────────────────────────────────────────────

struct ChannelStep {
    bool send;
    bool expect_closed;
    int64_t value;
    int64_t expected;
};

struct ChannelCoro {
    // Must stay first: keel_sl_coro_step/destroy read these as the LLVM
    // switched-resume ABI words {resume, destroy}.
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_mpmc_chan_t* channel;
    const ChannelStep* steps;
    size_t step_count;
    size_t stage;
    int64_t received;
    bool waiting;
    std::atomic<int>* completed;
    std::atomic<int>* failed;
};

void channel_coro_finish(ChannelCoro* task, bool failed) {
    if (failed) task->failed->fetch_add(1, std::memory_order_relaxed);
    task->resume = nullptr;
    task->completed->fetch_add(1, std::memory_order_relaxed);
}

bool channel_coro_accept(ChannelCoro* task, const ChannelStep& step) {
    const std::int64_t wait_status = keel_sl_last_status();
    if (step.expect_closed) return wait_status == KEEL_SYNC_WAIT_CLOSED;
    return wait_status == KEEL_WAIT_OK &&
           (step.send || task->received == step.expected);
}

void channel_coro_resume(void* handle) {
    auto* task = static_cast<ChannelCoro*>(handle);
    for (;;) {
        if (task->stage >= task->step_count) {
            channel_coro_finish(task, false);
            return;
        }
        const ChannelStep& step = task->steps[task->stage];
        if (task->waiting) {
            task->waiting = false;
            if (!channel_coro_accept(task, step)) {
                channel_coro_finish(task, true);
                return;
            }
            task->stage += 1;
            continue;
        }
        const auto channel = reinterpret_cast<std::intptr_t>(task->channel);
        const std::int32_t status =
            step.send ? keel_sl_chan_send_try(channel, step.value)
                      : keel_sl_chan_recv_try(
                            channel, reinterpret_cast<std::intptr_t>(&task->received));
        if (status == KEEL_SL_PENDING) {
            const std::int32_t armed =
                step.send ? keel_sl_chan_send_arm(channel, step.value)
                          : keel_sl_chan_recv_arm(
                                channel, reinterpret_cast<std::intptr_t>(&task->received));
            if (armed == KEEL_SL_PENDING) {
                task->waiting = true;
                return;
            }
            if (armed != 0) {
                channel_coro_finish(task, true);
                return;
            }
        } else if (status != 0) {
            channel_coro_finish(task, true);
            return;
        }

        if (!channel_coro_accept(task, step)) {
            channel_coro_finish(task, true);
            return;
        }
        task->stage += 1;
    }
}

void channel_coro_destroy(void* handle) {
    delete static_cast<ChannelCoro*>(handle);
}

void* channel_coro_entry(void* arg) { return arg; }

ChannelCoro* make_channel_coro(keel_mpmc_chan_t* channel, const ChannelStep* steps,
                               size_t step_count, std::atomic<int>* completed,
                               std::atomic<int>* failed) {
    return new ChannelCoro{channel_coro_resume, channel_coro_destroy, channel, steps, step_count,
                           0, 0, false, completed, failed};
}

void test_unbuffered_channel_ping_pong() {
    for (int iteration = 0; iteration < 64; ++iteration) {
        keel_mpmc_chan_t* channel = keel_mpmc_chan_create(0);
        require(channel != nullptr, "unbuffered channel creation failed");
        std::atomic<int> completed{0};
        std::atomic<int> failed{0};
        const ChannelStep receiver_steps[] = {
            {false, false, 0, 11},
            {true, false, 22, 0},
        };
        const ChannelStep sender_steps[] = {
            {true, false, 11, 0},
            {false, false, 0, 22},
        };
        ChannelCoro* receiver =
            make_channel_coro(channel, receiver_steps, 2, &completed, &failed);
        ChannelCoro* sender = make_channel_coro(channel, sender_steps, 2, &completed, &failed);

        keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
        require(sched != nullptr, "local scheduler creation failed");
        require(keel_sl_sched_spawn(sched, channel_coro_entry, receiver) == KEEL_SPAWN_OK,
                "receiver spawn failed");
        require(keel_sl_sched_spawn(sched, channel_coro_entry, sender) == KEEL_SPAWN_OK,
                "sender spawn failed");
        const std::int64_t deadline =
            static_cast<std::int64_t>(keel_monotonic_now_ns()) + INT64_C(5'000'000'000);
        require(keel_sl_sched_wait_idle(sched, deadline) == 1,
                "unbuffered ping-pong tasks did not drain");
        require(completed.load() == 2, "both ping-pong tasks must complete");
        require(failed.load() == 0, "unbuffered channel transfer was lost or corrupted");
        keel_sl_sched_destroy(sched);
        keel_mpmc_chan_destroy(channel);
    }
}

void test_buffered_close_drains_and_wakes() {
    std::atomic<int> completed{0};
    std::atomic<int> failed{0};
    const ChannelStep drain_steps[] = {
        {false, false, 0, 1},
        {false, false, 0, 2},
        {false, false, 0, 3},
        {false, true, 0, 0},
    };

    keel_mpmc_chan_t* channel = keel_mpmc_chan_create(4);
    require(channel != nullptr, "buffered channel creation failed");
    for (int64_t value = 1; value <= 3; ++value) {
        keel_wait_status_t status = KEEL_SYNC_WAIT_CLOSED;
        require(keel_mpmc_chan_try_send_status(channel, value, &status) &&
                    status == KEEL_WAIT_OK,
                "pre-close send failed");
    }
    keel_mpmc_chan_close(channel);

    ChannelCoro* drain =
        make_channel_coro(channel, drain_steps, 4, &completed, &failed);
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != nullptr, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, channel_coro_entry, drain) == KEEL_SPAWN_OK,
            "draining receiver spawn failed");
    const std::int64_t deadline =
        static_cast<std::int64_t>(keel_monotonic_now_ns()) + INT64_C(5'000'000'000);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1,
            "buffered close drain did not complete");
    require(completed.load() == 1, "draining receiver must complete");
    require(failed.load() == 0, "closed channel must drain all pre-close items");
    keel_sl_sched_destroy(sched);
    keel_mpmc_chan_destroy(channel);

    completed.store(0);
    const ChannelStep close_step[] = {{false, true, 0, 0}};
    keel_mpmc_chan_t* waiting_channel = keel_mpmc_chan_create(1);
    require(waiting_channel != nullptr, "waiting channel creation failed");
    ChannelCoro* waiter =
        make_channel_coro(waiting_channel, close_step, 1, &completed, &failed);
    sched = keel_sl_sched_create_local(0);
    require(sched != nullptr, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, channel_coro_entry, waiter) == KEEL_SPAWN_OK,
            "closing receiver spawn failed");
    const std::int64_t arm_deadline =
        static_cast<std::int64_t>(keel_monotonic_now_ns()) + INT64_C(5'000'000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "receiver must park before the direct close");
    keel_mpmc_chan_close(waiting_channel);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1,
            "direct channel close must wake a parked receiver");
    require(completed.load() == 1, "close-woken receiver must complete");
    require(failed.load() == 0, "direct close must report CLOSED");
    keel_sl_sched_destroy(sched);
    keel_mpmc_chan_destroy(waiting_channel);
}

// ── 4. parked-task destruction restores the active counter ──────────────────

struct ParkedCoro {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    std::atomic<int>* destroyed;
};

void parked_coro_resume(void* handle) {
    (void)handle;
    require(keel_sl_sleep_try(INT64_C(5'000'000'000)) == KEEL_SL_PENDING,
            "parked task must observe a pending sleep");
    require(keel_sl_sleep_arm(INT64_C(5'000'000'000)) == 0,
            "parked task sleep arm failed");
}

void parked_coro_destroy(void* handle) {
    auto* task = static_cast<ParkedCoro*>(handle);
    task->destroyed->fetch_add(1, std::memory_order_relaxed);
    delete task;
}

void* parked_coro_entry(void* arg) { return arg; }

void test_scheduler_destroy_releases_parked_task() {
    const keel_sl_stats_t before = keel_sl_global_stats();
    std::atomic<int> destroyed{0};
    auto* task = new ParkedCoro{parked_coro_resume, parked_coro_destroy, &destroyed};
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != nullptr, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, parked_coro_entry, task) == KEEL_SPAWN_OK,
            "parked task spawn failed");
    const std::int64_t arm_deadline =
        static_cast<std::int64_t>(keel_monotonic_now_ns()) + INT64_C(5'000'000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "five-second sleep must still be parked");
    keel_sl_sched_destroy(sched);
    require(destroyed.load() == 1, "scheduler destroy must destroy the parked coroutine");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "destroying a parked task must restore the global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "destroying a parked task must release its frame slab");
}

void test_scheduler_destroy_drains_ready_and_timer_tasks() {
    const keel_sl_stats_t before = keel_sl_global_stats();
    std::atomic<int> destroyed{0};
    std::atomic<int> ready_resumed{0};
    struct ReadyCoro {
        keel_sl_resume_fn_t resume;
        keel_sl_destroy_fn_t destroy;
        std::atomic<int>* resumed;
    };
    ReadyCoro ready_task{
        [](void* handle) {
            static_cast<ReadyCoro*>(handle)->resumed->fetch_add(1, std::memory_order_relaxed);
        },
        [](void*) {},
        &ready_resumed,
    };
    auto* timer_task =
        new ParkedCoro{parked_coro_resume, parked_coro_destroy, &destroyed};
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != nullptr, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, parked_coro_entry, timer_task) == KEEL_SPAWN_OK,
            "timer task spawn failed");
    const std::int64_t arm_deadline =
        static_cast<std::int64_t>(keel_monotonic_now_ns()) + INT64_C(5'000'000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "five-second sleep must remain timer-parked");

    require(keel_sl_sched_spawn(sched, parked_coro_entry, &ready_task) == KEEL_SPAWN_OK,
            "ready task spawn failed");
    keel_sl_sched_destroy(sched);

    require(ready_resumed.load() == 0, "scheduler destroy must not start a ready task");
    require(destroyed.load() == 1,
            "scheduler destroy must release the started timer-parked coroutine");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "destroying ready and timer tasks must restore the global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "destroying ready and timer tasks must release their frame slabs");
}

struct ChannelParkedCoro {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_mpmc_chan_t* channel;
    int64_t received;
    std::atomic<int>* destroyed;
};

void channel_parked_coro_resume(void* handle) {
    auto* task = static_cast<ChannelParkedCoro*>(handle);
    require(keel_sl_chan_recv_arm(reinterpret_cast<std::intptr_t>(task->channel),
                                  reinterpret_cast<std::intptr_t>(&task->received)) ==
                KEEL_SL_PENDING,
            "channel receiver must park");
}

void channel_parked_coro_destroy(void* handle) {
    auto* task = static_cast<ChannelParkedCoro*>(handle);
    task->destroyed->fetch_add(1, std::memory_order_relaxed);
    delete task;
}

void* channel_parked_coro_entry(void* arg) { return arg; }

void test_scheduler_destroy_cancels_channel_wait() {
    const keel_sl_stats_t before = keel_sl_global_stats();
    std::atomic<int> destroyed{0};
    keel_mpmc_chan_t* channel = keel_mpmc_chan_create(0);
    require(channel != nullptr, "unbuffered channel creation failed");
    auto* task = new ChannelParkedCoro{
        channel_parked_coro_resume, channel_parked_coro_destroy, channel, 0, &destroyed};
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != nullptr, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, channel_parked_coro_entry, task) == KEEL_SPAWN_OK,
            "channel-parked task spawn failed");
    const std::int64_t arm_deadline =
        static_cast<std::int64_t>(keel_monotonic_now_ns()) + INT64_C(5'000'000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "receiver must be parked on the channel");

    keel_sl_sched_destroy(sched);
    require(destroyed.load() == 1,
            "scheduler destroy must release the channel-parked coroutine");
    keel_wait_status_t status = KEEL_WAIT_PENDING;
    (void)keel_mpmc_chan_try_send_status(channel, 7, &status);
    keel_mpmc_chan_close(channel);
    keel_mpmc_chan_destroy(channel);

    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "canceling a channel wait must restore the global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "canceling a channel wait must release the task frame slab");
}

void test_negative_sleep_status() {
    require(keel_sl_sleep_try(-1) == KEEL_IO_OTHER,
            "negative sleep try must return KEEL_IO_OTHER");
    require(keel_sl_sleep_arm(-1) == KEEL_IO_OTHER,
            "negative sleep arm must return KEEL_IO_OTHER");
}

// ── 5. manager shutdown drains unmanaged native work ────────────────────────

void native_manager_task(void* arg) {
    static_cast<std::atomic<int>*>(arg)->fetch_add(1, std::memory_order_relaxed);
}

void test_manager_destroy_drains_native_tasks() {
    std::atomic<int> completed{0};
    const int64_t manager = keel_vthread_local_create(0);
    require(manager != 0, "local vthread manager creation failed");
    require(keel_vthread_spawn_native(manager, native_manager_task, &completed) == KEEL_SPAWN_OK,
            "native manager task spawn failed");
    keel_vthread_destroy(manager);
    require(completed.load() == 1, "manager destroy must drain native tasks first");
}

// ── 6. 10,000 concurrent sleeping tasks + switched-resume ABI ───────────────

struct SleepTask {
    // Must stay first: keel_sl_coro_step/destroy read these as the LLVM
    // switched-resume ABI words {resume, destroy}.
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    void* frame;
    int stage;
    std::atomic<int>* completed;
};

void* sleep_entry(void* arg) {
    auto* task = static_cast<SleepTask*>(arg);
    // Exercise the per-task slab from inside a live stackless task.
    task->frame = keel_async_frame_alloc(64);
    return task;
}

void sleep_resume(void* handle) {
    auto* task = static_cast<SleepTask*>(handle);
    if (task->stage == 0) {
        task->stage = 1;
        keel_sl_sleep_arm(50'000);
        return;
    }
    keel_async_frame_free(task->frame, 64);
    task->frame = nullptr;
    task->resume = nullptr;
    task->completed->fetch_add(1, std::memory_order_relaxed);
}

void sleep_destroy(void* handle) {
    delete static_cast<SleepTask*>(handle);
}

void test_ten_thousand_sleeping_tasks() {
    constexpr int kTasks = 10'000;
    keel_sl_stats_t before = keel_sl_global_stats();
    std::atomic<int> completed{0};
    std::vector<SleepTask*> tasks;
    tasks.reserve(kTasks);

    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != nullptr, "local scheduler creation failed");
    for (int i = 0; i < kTasks; ++i) {
        auto* task = new SleepTask{sleep_resume, sleep_destroy, nullptr, 0, &completed};
        tasks.push_back(task);
        require(keel_sl_sched_spawn(sched, sleep_entry, task) == KEEL_SPAWN_OK,
                "sleep task spawn failed");
    }
    const std::int64_t deadline =
        static_cast<std::int64_t>(keel_monotonic_now_ns()) + INT64_C(10'000'000'000);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1, "sleeping tasks did not drain");
    require(completed.load() == kTasks, "not all stackless tasks woke and completed");

    keel_sl_stats_t stats = keel_sl_sched_stats(sched);
    require(stats.spawned == kTasks, "scheduler must count 10,000 spawned tasks");
    require(stats.completed == kTasks, "scheduler must count 10,000 completed tasks");
    require(stats.active == 0, "scheduler must have no active tasks after draining");
    require(stats.suspends >= kTasks, "each task must have recorded its sleep arm");
    keel_sl_sched_destroy(sched);

    keel_sl_stats_t after = keel_sl_global_stats();
    require(after.frame_bytes_live == before.frame_bytes_live,
            "per-task slabs must release all live frame bytes");
    require(after.frame_bytes_peak > before.frame_bytes_peak,
            "10,000 sleeping tasks must allocate real coroutine frames");
    require(after.frame_bytes_peak / kTasks < 1024,
            "stackless tasks must stay under 1 KiB of live frame bytes each");
}

// ── 4. end-to-end stackful/stackless parity ─────────────────────────────────

struct ProcessResult {
    int status = -1;
    std::string out;
    std::string err;
};

#if !defined(_WIN32)
std::string shell_quote(const std::string& value) {
    std::string quoted = "'";
    for (const char c : value) {
        if (c == '\'') quoted += "'\\''";
        else quoted += c;
    }
    quoted += '\'';
    return quoted;
}

std::string read_text(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    std::ostringstream text;
    text << input.rdbuf();
    return text.str();
}

ProcessResult run_process(const fs::path& executable, const std::vector<std::string>& arguments) {
    ProcessResult result;
    const std::string unique = std::to_string(static_cast<long long>(::getpid()));
    const fs::path out_path = fs::temp_directory_path() / ("keel-stackless-" + unique + ".out");
    const fs::path err_path = fs::temp_directory_path() / ("keel-stackless-" + unique + ".err");
    std::string command = shell_quote(executable.string());
    for (const auto& argument : arguments) command += " " + shell_quote(argument);
    command += " > " + shell_quote(out_path.string()) + " 2> " + shell_quote(err_path.string());
    const int raw = std::system(command.c_str());
    if (raw == -1) result.status = 127;
    else if (WIFEXITED(raw)) result.status = WEXITSTATUS(raw);
    else if (WIFSIGNALED(raw)) result.status = 128 + WTERMSIG(raw);
    result.out = read_text(out_path);
    result.err = read_text(err_path);
    std::error_code error;
    fs::remove(out_path, error);
    fs::remove(err_path, error);
    return result;
}

fs::path write_temp_source(const std::string& stem, const std::string& source) {
    static std::atomic<unsigned> sequence{0};
    const fs::path path =
        fs::temp_directory_path() /
        ("keel-stackless-" + stem + "-" + std::to_string(static_cast<long long>(::getpid())) +
         "-" + std::to_string(sequence.fetch_add(1)) + ".keel");
    std::ofstream output(path, std::ios::binary);
    output << source;
    output.close();
    require(output.good(), "failed to write temporary Keel source");
    return path;
}

ProcessResult run_source(const fs::path& compiler, const std::string& stem,
                         const std::string& source) {
    const fs::path path = write_temp_source(stem, source);
    ProcessResult result =
        run_process(compiler, {"run", "-O3", "--coro-mode=auto", path.string()});
    std::error_code error;
    fs::remove(path, error);
    return result;
}

void require_stackless_stats(const ProcessResult& result) {
    require(result.err.find("stackless spawned=") != std::string::npos,
            "stackless run must report statistics");
    require(result.err.find("spawned=1 ") != std::string::npos,
            "exactly one root must be lowered; the CoMutex root stays stackful");
    require(result.err.find("suspends=4 ") != std::string::npos,
            "spilled child and nested awaits must record four suspensions");
    const std::size_t peak_pos = result.err.find("peak=");
    require(peak_pos != std::string::npos, "stackless run must report frame peak bytes");
    const std::int64_t peak = std::stoll(result.err.substr(peak_pos + 5));
    require(peak > static_cast<std::int64_t>(KEEL_ASYNC_FRAME_INITIAL),
            "the regression fixture must spill past the 512 B base slab chunk");
}

void test_end_to_end_parity(const fs::path& compiler, const fs::path& fixture) {
    struct Mode {
        const char* opt;
        const char* coro;
        bool stackless;
    };
    const Mode modes[] = {
        {"-O0", "stackful", false},
        {"-O0", "stackless", true},
        {"-O0", "auto", false},
        {"-O3", "stackful", false},
        {"-O3", "stackless", true},
        {"-O3", "auto", true},
    };
    std::string expected_stdout;
    for (const Mode& mode : modes) {
        const std::string label =
            std::string(mode.opt) + " --coro-mode=" + mode.coro;
        const ProcessResult result = run_process(
            compiler, {"run", mode.opt, std::string("--coro-mode=") + mode.coro, fixture.string()});
        require(result.status == 0, label + " failed:\n" + result.err);
        require(result.out.find("result=99655") != std::string::npos,
                label + " produced the wrong logical result:\n" + result.out);
        if (expected_stdout.empty()) {
            expected_stdout = result.out;
        } else {
            require(result.out == expected_stdout,
                    label + " stdout differs from the stackful baseline");
        }
        if (mode.stackless) require_stackless_stats(result);
    }
}

void test_conservative_fallback(const fs::path& compiler) {
    struct FallbackCase {
        const char* stem;
        const char* marker;
        const char* source;
    };
    const FallbackCase cases[] = {
        {
            "fallback-indirect",
            "fallback indirect ok",
            R"KEEL(package fallback_indirect
import std.task.{TaskMgr, SpawnErr}
extern "c" fn keel_sl_stats_spawned() -> i64
fn plus_one(value: i64) -> i64 { return value + 1 }
fn main() -> i64 {
    let mgr = TaskMgr.isolated(1, 4)
    defer mgr.destroy()
    let callback: fn(i64) -> i64 = plus_one
    let bias = 40
    let closure = move || { return bias + 1 }
    mgr.spawn(move || {
        assert_eq(callback(0) + closure(), 42)
    }) catch |_| { assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)
    eprintln("fallback indirect ok")
    return 0
}
)KEEL",
        },
        {
            "fallback-scopes",
            "fallback scopes ok",
            R"KEEL(package fallback_scopes
import std.mem.{ArenaMgr}
import std.task.{TaskMgr, SpawnErr}
extern "c" fn keel_sl_stats_spawned() -> i64
const REQUEST: Key[i64] = Key[i64] {}
struct Box { value: i64 }
fn scoped(arena: ArenaMgr) -> i64 {
    let value = with (mem: arena) {
        let item = new Box { value: 7 }
        item.value
    }
    return value
}
fn main() -> i64 {
    let mgr = TaskMgr.isolated(1, 4)
    defer mgr.destroy()
    mgr.spawn(move || {
        let arena = ArenaMgr.create(4096)
        defer arena.destroy()
        let mem_value = scoped(arena)
        let ctx_value = with (REQUEST: 5) {
            context.get(REQUEST) orelse 0
        }
        assert_eq(mem_value + ctx_value, 12)
    }) catch |_| { assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)
    eprintln("fallback scopes ok")
    return 0
}
)KEEL",
        },
        {
            "fallback-err",
            "fallback err ok",
            R"KEEL(package fallback_err
import std.task.{TaskMgr, SpawnErr}
import std.err.{ServiceErrMgr}
extern "c" fn keel_sl_stats_spawned() -> i64
fn main() -> i64 {
    let mgr = TaskMgr.isolated(1, 4)
    defer mgr.destroy()
    mgr.spawn(move || {
        let err_mgr = ServiceErrMgr.create()
        defer err_mgr.destroy()
        with (err: err_mgr) {
            assert_msg(false, "handled")
        }
        assert_eq(err_mgr.trap_count(), 1)
    }) catch |_| { assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)
    eprintln("fallback err ok")
    return 0
}
)KEEL",
        },
        {
            "fallback-blocking",
            "fallback blocking ok",
            R"KEEL(package fallback_blocking
import std.task.{TaskMgr, SpawnErr}
import std.sync.{CoMutex}
extern "c" fn keel_sl_stats_spawned() -> i64
fn main() -> i64 {
    let mgr = TaskMgr.isolated(1, 4)
    defer mgr.destroy()
    let mutex = CoMutex.create()
    defer mutex.destroy()
    mgr.spawn(move || {
        mutex.lock()
        mutex.unlock()
    }) catch |_| { assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)
    eprintln("fallback blocking ok")
    return 0
}
)KEEL",
        },
    };

    for (const FallbackCase& test : cases) {
        const ProcessResult result = run_source(compiler, test.stem, test.source);
        require(result.status == 0,
                std::string(test.stem) + " must stay on the stackful fallback cleanly:\n" +
                    result.err);
        require(result.err.find(test.marker) != std::string::npos,
                std::string(test.stem) + " did not run to completion");
    }
}

void test_nested_child_cleanup_ir(const fs::path& compiler) {
    const std::string source = R"KEEL(package nested_cleanup
import std.io.{Reactor, IoErr}
import std.task.{TaskMgr, SpawnErr}
fn child(reactor: Reactor, value: i64) -> i64 {
    match reactor.sleep_ns(5000000000) {
        Ok(_) => {},
        Err(_) => {},
    }
    return value + 1
}
fn parent(reactor: Reactor) -> i64 {
    return child(reactor, 41)
}
fn main() -> i64 {
    let mgr = TaskMgr.isolated(1, 4)
    defer mgr.destroy()
    let reactor = Reactor.create()
    defer reactor.destroy()
    mgr.spawn(move || {
        assert_eq(parent(reactor), 42)
    }) catch |_| { assert_eq(0, 1) }
    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)
    return 0
}
)KEEL";
    const fs::path path = write_temp_source("nested-cleanup", source);
    const ProcessResult result =
        run_process(compiler, {"check", path.string(), "--emit-llvm", "-O3",
                               "--coro-mode=stackless"});
    std::error_code error;
    fs::remove(path, error);
    require(result.status == 0, "nested cleanup IR emission failed:\n" + result.err);

    const std::string label = "sl.await.keel_fn_child.cleanup:";
    const std::size_t child_pos = result.out.find(label);
    require(child_pos != std::string::npos, "nested child cleanup block is missing");
    const std::size_t function_end = result.out.find("\n}", child_pos);
    require(function_end != std::string::npos, "nested child cleanup function is truncated");
    const std::string cleanup = result.out.substr(child_pos, function_end - child_pos);
    require(cleanup.find("sl.child.abort") != std::string::npos &&
                cleanup.find("keel_sl_coro_destroy") != std::string::npos,
            "destroying a suspended parent must destroy its nested child first");
}
#endif

}  // namespace

int main(int argc, char** argv) {
    test_completed_poll_slot_ir();
    test_slab_bump_growth_and_free();
    test_slab_budget_overflow_is_fatal();
    test_async_backtrace_chain();
    test_unbuffered_channel_ping_pong();
    test_buffered_close_drains_and_wakes();
    test_scheduler_destroy_releases_parked_task();
    test_scheduler_destroy_drains_ready_and_timer_tasks();
    test_scheduler_destroy_cancels_channel_wait();
    test_negative_sleep_status();
    test_manager_destroy_drains_native_tasks();
    test_ten_thousand_sleeping_tasks();
#if !defined(_WIN32)
    if (argc >= 3) {
        test_end_to_end_parity(fs::path(argv[1]), fs::path(argv[2]));
        test_conservative_fallback(fs::path(argv[1]));
        test_nested_child_cleanup_ir(fs::path(argv[1]));
    } else {
        std::fprintf(stderr, "stackless e2e parity skipped: expected <keelc> <fixture>\n");
    }
#else
    (void)argc;
    (void)argv;
#endif
    std::printf("stackless coroutine tests passed\n");
    return 0;
}
