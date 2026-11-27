// Tier 4 stackless coroutine tests.
//
// Covers the per-task bump slab, async backtrace records, the scheduler's
// 10k-task sleep/wake path, the switched-resume {resume, destroy} ABI, and an
// end-to-end stackful/stackless parity run of the demo fixture.
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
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

// ── 3. 10,000 concurrent sleeping tasks + switched-resume ABI ───────────────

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

void require_stackless_stats(const ProcessResult& result) {
    require(result.err.find("stackless spawned=") != std::string::npos,
            "stackless run must report statistics");
    require(result.err.find("spawned=1 ") != std::string::npos,
            "exactly one root must be lowered; the CoMutex root stays stackful");
    require(result.err.find("suspends=0") == std::string::npos,
            "stackless run must record real suspension points");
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
        require(result.out.find("result=1927") != std::string::npos,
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
#endif

}  // namespace

int main(int argc, char** argv) {
    test_slab_bump_growth_and_free();
    test_slab_budget_overflow_is_fatal();
    test_async_backtrace_chain();
    test_ten_thousand_sleeping_tasks();
#if !defined(_WIN32)
    if (argc >= 3) {
        test_end_to_end_parity(fs::path(argv[1]), fs::path(argv[2]));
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
