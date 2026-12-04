/*
 * Assertion map from tests/test_stackless_coro.cpp, in main's execution order.
 * Each test_* function maps to its namesake in the C++ file. Assertions in
 * backtrace_entry, parked_coro_resume and channel_parked_coro_resume stay in
 * those callbacks. The three trivial entry callbacks share coro_entry.
 *
 * - The completed-poll test parses the original KIR, emits LLVM at O0 and
 *   checks the completed branch, early Ready return and slot sentinel.
 * - The slab tests check bump offsets, chunk growth, LIFO rewind and base
 *   chunk retention. The child process checks trap status 101 on overflow.
 * - The backtrace test pushes root/mid/leaf, marks suspension points, formats
 *   and pops in reverse order, then checks the length and full trace.
 * - The channel tests check try/arm/resume statuses and payloads across 64
 *   rendezvous runs, FIFO close drain, and close after the receiver parks.
 * - The destroy tests check timer, ready-plus-timer and channel cases for
 *   destroy counts, an unstarted ready task, and active/slab accounting.
 *   After channel cancellation, probe send, close and destroy in that order.
 * - Check both negative sleep statuses, then drain native work through
 *   manager destruction, then check completion, suspension and frame counters
 *   for 10,000 sleeping tasks. The scheduler owns the heap coroutine handles.
 * - With <keelc> <fixture> on POSIX, run the six demo modes, compare stdout and
 *   check stackless stats. Run the four auto-mode fallbacks and inspect the
 *   nested child cleanup IR using the original embedded Keel sources.
 *
 * Compile this file as C99 and link with keel_rt and keel_codegen, using the
 * same transitive link inputs as the original test. Run without arguments for
 * the runtime and completed-poll checks or pass the compiler and fixture for
 * the full suite. The CTest preset uses a TMPDIR under the checkout so
 * temporary Keel sources pick up that checkout's standard library.
 */
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "keel/codegen/kir_backend.h"
#include "keel/runtime/rt_stackless.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <io.h>
#define test_fileno _fileno
#define test_dup _dup
#define test_dup2 _dup2
#define test_close _close
#else
#include <errno.h>
#include <spawn.h>
#include <sys/wait.h>
#include <unistd.h>
#define test_fileno fileno
#define test_dup dup
#define test_dup2 dup2
#define test_close close
#endif

/*
 * These ABI declarations use only opaque channels and scalar values. Their
 * runtime headers (rt_sync, rt_keel_abi, rt_coro, rt_io and rt_internal)
 * also expose C11 atomics. Keep the declarations here compatible with C99.
 */
typedef struct keel_mpmc_chan keel_mpmc_chan_t;
typedef int32_t keel_wait_status_t;
enum {
    KEEL_SPAWN_OK = 0,
    KEEL_WAIT_PENDING = 0,
    KEEL_WAIT_OK = 1,
    KEEL_SYNC_WAIT_CLOSED = 4,
    KEEL_IO_OTHER = 10,
};
keel_mpmc_chan_t* keel_mpmc_chan_create(size_t capacity);
void keel_mpmc_chan_close(keel_mpmc_chan_t* channel);
void keel_mpmc_chan_destroy(keel_mpmc_chan_t* channel);
bool keel_mpmc_chan_try_send_status(keel_mpmc_chan_t* channel, int64_t value,
                                   keel_wait_status_t* status);
int64_t keel_vthread_local_create(int64_t max_tasks);
int64_t keel_vthread_spawn_native(int64_t manager, void (*fn)(void*), void* arg);
void keel_vthread_destroy(int64_t manager);
uint64_t keel_monotonic_now_ns(void);

static void require(bool condition, const char* message, ...) {
    if (condition) return;
    va_list args;
    va_start(args, message);
    fputs("stackless test failure: ", stderr);
    vfprintf(stderr, message, args);
    fputc('\n', stderr);
    va_end(args);
    abort();
}

static char* read_capture(FILE* capture, size_t* size_out) {
    require(fseek(capture, 0, SEEK_END) == 0, "cannot seek to end of captured output");
    const long length = ftell(capture);
    require(length >= 0 && (uintmax_t)length < SIZE_MAX, "invalid captured output length");
    require(fseek(capture, 0, SEEK_SET) == 0, "cannot rewind captured output");
    const size_t size = (size_t)length;
    char* text = malloc(size + 1);
    require(text != NULL, "captured output allocation failed");
    require(fread(text, 1, size, capture) == size, "cannot read captured output");
    text[size] = '\0';
    require(fclose(capture) == 0, "cannot close captured output");
    if (size_out != NULL) *size_out = size;
    return text;
}

static void test_completed_poll_slot_ir(void) {
    static const char kir[] =
        "KIR 2\n"
        "FN once i64\n"
        "RET (int 42)\n"
        "ENDFN\n"
        "ATTR fn once may_suspend\n";

    FILE* capture = tmpfile();
    require(capture != NULL, "cannot create LLVM IR capture");
    require(fflush(stdout) == 0, "cannot flush stdout before capturing LLVM IR");
    const int stdout_fd = test_fileno(stdout);
    const int saved_stdout = test_dup(stdout_fd);
    require(saved_stdout >= 0, "cannot save stdout");
    require(test_dup2(test_fileno(capture), stdout_fd) >= 0, "cannot capture LLVM IR");
    const int64_t status = keel_backend_inspect_kir(kir, 0, 1, NULL, NULL, 0);
    const int flush_status = fflush(stdout);
    const int restore_status = test_dup2(saved_stdout, stdout_fd);
    const int close_status = test_close(saved_stdout);
    require(restore_status >= 0 && close_status == 0, "cannot restore stdout");
    require(flush_status == 0, "cannot flush captured LLVM IR");
    /* The inspector reports invalid KIR as 2 and emission failure as 1. */
    require(status != 2, "KIR deserialization failed");
    require(status == 0, "LLVM IR emission failed");

    char* ir = read_capture(capture, NULL);
    const char* poll = strstr(ir, "define i32 @keel_sl_fn_once(");
    require(poll != NULL, "generated poll function is missing");
    char* end = strstr(poll, "\n}");
    require(end != NULL, "generated poll function is truncated");
    *end = '\0';
    const char* completed = strstr(poll, "completed:");
    const char* ready = strstr(poll, "ret i32 0");
    require(strstr(poll, "icmp eq ptr") != NULL &&
                strstr(poll, "label %completed, label %unfinished") != NULL &&
                completed != NULL && ready != NULL && completed < ready &&
                strstr(poll, "store ptr inttoptr (i64 1 to ptr)") != NULL,
            "Ready preserves the result and repolling returns before creating a new frame");
    free(ir);
}

static size_t align16(size_t value) {
    return (value + 15u) & ~(size_t)15;
}

// 1. per-task segmented bump slab

static void test_slab_bump_growth_and_free(void) {
    keel_async_slab_t slab = {0};
    keel_async_slab_init(&slab, 64u * 1024u);

    void* first = keel_async_slab_alloc(&slab, 100);
    void* second = keel_async_slab_alloc(&slab, 300);
    require(first && second, "slab allocation failed");
    require((uintptr_t)second == (uintptr_t)first + align16(100),
            "second allocation must be an O(1) bump from the first");
    require(slab.live == KEEL_ASYNC_FRAME_INITIAL,
            "the 512 B initial chunk must serve the first two allocations");

    // 112 + 304 bytes are used in the 512 B chunk; a third 304 B allocation
    // must chain a fresh 1 KiB chunk.
    void* third = keel_async_slab_alloc(&slab, 300);
    require(third != NULL, "overflow chunk allocation failed");
    require((uintptr_t)third != (uintptr_t)second + align16(300),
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
    require(slab.current->prev == NULL, "base chunk must not be released");
    keel_async_slab_destroy(&slab);
}

static void test_slab_budget_overflow_is_fatal(void) {
#if !defined(_WIN32)
    keel_async_slab_t slab = {0};
    keel_async_slab_init(&slab, 600);
    void* base = keel_async_slab_alloc(&slab, 512);
    require(base != NULL, "base chunk allocation failed");

    const pid_t child = fork();
    require(child >= 0, "fork failed");
    if (child == 0) {
        // Exceeding KEEL_ASYNC_FRAME_LIMIT must go through keel_rt_fatal_trap.
        (void)freopen("/dev/null", "w", stderr);
        (void)keel_async_slab_alloc(&slab, 200);
        _Exit(0);
    }
    int status = 0;
    require(waitpid(child, &status, 0) == child, "waitpid failed");
    require(WIFEXITED(status), "budget overflow must exit, not signal");
    require(WEXITSTATUS(status) == 101, "budget overflow must exit with trap status 101");
    keel_async_slab_destroy(&slab);
#endif
}

// 2. async backtrace chain

typedef struct {
    char text[256];
} backtrace_probe;

static void* backtrace_entry(void* arg) {
    backtrace_probe* probe = arg;
    keel_async_frame_hdr_t root = {0};
    keel_async_frame_hdr_t mid = {0};
    keel_async_frame_hdr_t leaf = {0};
    keel_async_frame_push(&root, "root", 32);
    keel_async_frame_push(&mid, "mid", 48);
    keel_async_frame_push(&leaf, "leaf", 64);
    keel_async_frame_set_point(&mid, 1);
    keel_async_frame_set_point(&leaf, 2);
    const size_t written = keel_async_backtrace_format(probe->text, sizeof(probe->text));
    keel_async_frame_pop(&leaf);
    keel_async_frame_pop(&mid);
    keel_async_frame_pop(&root);
    require(written == strlen("leaf@suspend#2 -> mid@suspend#1 -> root"),
            "backtrace length mismatch");
    return NULL;
}

static void test_async_backtrace_chain(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    backtrace_probe probe = {0};
    require(keel_sl_sched_spawn(sched, backtrace_entry, &probe) == KEEL_SPAWN_OK,
            "backtrace task spawn failed");
    require(keel_sl_sched_wait_idle(sched, 0) == 1, "backtrace task did not drain");
    require(strcmp(probe.text, "leaf@suspend#2 -> mid@suspend#1 -> root") == 0,
            "unexpected backtrace: %s", probe.text);
    keel_sl_sched_destroy(sched);
}

// 3. stackless channel waits

/* Local schedulers and the local vthread manager run callbacks on the owner
 * thread as it drains or destroys them, so the callback counters are plain int. */

typedef struct {
    bool send;
    bool expect_closed;
    int64_t value;
    int64_t expected;
} channel_step;

typedef struct {
    // Must stay first: keel_sl_coro_step/destroy read these as the LLVM
    // switched-resume ABI words {resume, destroy}.
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_mpmc_chan_t* channel;
    const channel_step* steps;
    size_t step_count;
    size_t stage;
    int64_t received;
    bool waiting;
    int* completed;
    int* failed;
} channel_coro;

static void channel_coro_finish(channel_coro* task, bool failed) {
    if (failed) ++*task->failed;
    task->resume = NULL;
    ++*task->completed;
}

static bool channel_coro_accept(const channel_coro* task, const channel_step* step) {
    const int64_t wait_status = keel_sl_last_status();
    if (step->expect_closed) return wait_status == KEEL_SYNC_WAIT_CLOSED;
    return wait_status == KEEL_WAIT_OK &&
           (step->send || task->received == step->expected);
}

static void channel_coro_resume(void* handle) {
    channel_coro* task = handle;
    for (;;) {
        if (task->stage >= task->step_count) {
            channel_coro_finish(task, false);
            return;
        }
        const channel_step* step = &task->steps[task->stage];
        if (task->waiting) {
            task->waiting = false;
            if (!channel_coro_accept(task, step)) {
                channel_coro_finish(task, true);
                return;
            }
            task->stage += 1;
            continue;
        }
        const intptr_t channel = (intptr_t)task->channel;
        const intptr_t slot = (intptr_t)&task->received;
        const int32_t status =
            step->send ? keel_sl_chan_send_try(channel, step->value)
                      : keel_sl_chan_recv_try(channel, slot);
        if (status == KEEL_SL_PENDING) {
            const int32_t armed =
                step->send ? keel_sl_chan_send_arm(channel, step->value)
                          : keel_sl_chan_recv_arm(channel, slot);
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

static void channel_coro_destroy(void* handle) {
    free(handle);
}

static void* coro_entry(void* arg) {
    return arg;
}

static channel_coro* make_channel_coro(keel_mpmc_chan_t* channel, const channel_step* steps,
                                       size_t step_count, int* completed, int* failed) {
    channel_coro* task = malloc(sizeof(*task));
    require(task != NULL, "channel coroutine allocation failed");
    *task = (channel_coro){channel_coro_resume, channel_coro_destroy, channel, steps,
                          step_count, 0, 0, false, completed, failed};
    return task;
}

static void test_unbuffered_channel_ping_pong(void) {
    for (int iteration = 0; iteration < 64; ++iteration) {
        keel_mpmc_chan_t* channel = keel_mpmc_chan_create(0);
        require(channel != NULL, "unbuffered channel creation failed");
        int completed = 0;
        int failed = 0;
        const channel_step receiver_steps[] = {
            {false, false, 0, 11},
            {true, false, 22, 0},
        };
        const channel_step sender_steps[] = {
            {true, false, 11, 0},
            {false, false, 0, 22},
        };
        channel_coro* receiver = make_channel_coro(channel, receiver_steps, 2, &completed, &failed);
        channel_coro* sender = make_channel_coro(channel, sender_steps, 2, &completed, &failed);

        keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
        require(sched != NULL, "local scheduler creation failed");
        require(keel_sl_sched_spawn(sched, coro_entry, receiver) == KEEL_SPAWN_OK,
                "receiver spawn failed");
        require(keel_sl_sched_spawn(sched, coro_entry, sender) == KEEL_SPAWN_OK,
                "sender spawn failed");
        const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000000);
        require(keel_sl_sched_wait_idle(sched, deadline) == 1,
                "unbuffered ping-pong tasks did not drain");
        require(completed == 2, "both ping-pong tasks must complete");
        require(failed == 0, "unbuffered channel transfer was lost or corrupted");
        keel_sl_sched_destroy(sched);
        keel_mpmc_chan_destroy(channel);
    }
}

static void test_buffered_close_drains_and_wakes(void) {
    int completed = 0;
    int failed = 0;
    const channel_step drain_steps[] = {
        {false, false, 0, 1},
        {false, false, 0, 2},
        {false, false, 0, 3},
        {false, true, 0, 0},
    };

    keel_mpmc_chan_t* channel = keel_mpmc_chan_create(4);
    require(channel != NULL, "buffered channel creation failed");
    for (int64_t value = 1; value <= 3; ++value) {
        keel_wait_status_t status = KEEL_SYNC_WAIT_CLOSED;
        require(keel_mpmc_chan_try_send_status(channel, value, &status) && status == KEEL_WAIT_OK,
                "pre-close send failed");
    }
    keel_mpmc_chan_close(channel);

    channel_coro* drain = make_channel_coro(channel, drain_steps, 4, &completed, &failed);
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, coro_entry, drain) == KEEL_SPAWN_OK,
            "draining receiver spawn failed");
    const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000000);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1,
            "buffered close drain did not complete");
    require(completed == 1, "draining receiver must complete");
    require(failed == 0, "closed channel must drain all pre-close items");
    keel_sl_sched_destroy(sched);
    keel_mpmc_chan_destroy(channel);

    completed = 0;
    const channel_step close_step[] = {{false, true, 0, 0}};
    keel_mpmc_chan_t* waiting_channel = keel_mpmc_chan_create(1);
    require(waiting_channel != NULL, "waiting channel creation failed");
    channel_coro* waiter = make_channel_coro(waiting_channel, close_step, 1, &completed, &failed);
    sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, coro_entry, waiter) == KEEL_SPAWN_OK,
            "closing receiver spawn failed");
    const int64_t arm_deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "receiver must park before the direct close");
    keel_mpmc_chan_close(waiting_channel);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1,
            "direct channel close must wake a parked receiver");
    require(completed == 1, "close-woken receiver must complete");
    require(failed == 0, "direct close must report CLOSED");
    keel_sl_sched_destroy(sched);
    keel_mpmc_chan_destroy(waiting_channel);
}

// 4. parked-task destruction restores the active counter

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    int* destroyed;
} parked_coro;

static void parked_coro_resume(void* handle) {
    (void)handle;
    require(keel_sl_sleep_try(INT64_C(5000000000)) == KEEL_SL_PENDING,
            "parked task must observe a pending sleep");
    require(keel_sl_sleep_arm(INT64_C(5000000000)) == 0,
            "parked task sleep arm failed");
}

static void parked_coro_destroy(void* handle) {
    parked_coro* task = handle;
    ++*task->destroyed;
    free(task);
}

static parked_coro* make_parked_coro(int* destroyed) {
    parked_coro* task = malloc(sizeof(*task));
    require(task != NULL, "parked coroutine allocation failed");
    *task = (parked_coro){parked_coro_resume, parked_coro_destroy, destroyed};
    return task;
}

static void test_scheduler_destroy_releases_parked_task(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int destroyed = 0;
    parked_coro* task = make_parked_coro(&destroyed);
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, coro_entry, task) == KEEL_SPAWN_OK,
            "parked task spawn failed");
    const int64_t arm_deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "five-second sleep must still be parked");
    keel_sl_sched_destroy(sched);
    require(destroyed == 1, "scheduler destroy must destroy the parked coroutine");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "destroying a parked task must restore the global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "destroying a parked task must release its frame slab");
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    int* resumed;
} ready_coro;

static void ready_coro_resume(void* handle) {
    ready_coro* task = handle;
    ++*task->resumed;
}

static void ready_coro_destroy(void* handle) {
    (void)handle;
}

static void test_scheduler_destroy_drains_ready_and_timer_tasks(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int destroyed = 0;
    int ready_resumed = 0;
    ready_coro ready_task = {ready_coro_resume, ready_coro_destroy, &ready_resumed};
    parked_coro* timer_task = make_parked_coro(&destroyed);
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, coro_entry, timer_task) == KEEL_SPAWN_OK,
            "timer task spawn failed");
    const int64_t arm_deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "five-second sleep must remain timer-parked");

    require(keel_sl_sched_spawn(sched, coro_entry, &ready_task) == KEEL_SPAWN_OK,
            "ready task spawn failed");
    keel_sl_sched_destroy(sched);

    require(ready_resumed == 0, "scheduler destroy must not start a ready task");
    require(destroyed == 1,
            "scheduler destroy must release the started timer-parked coroutine");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "destroying ready and timer tasks must restore the global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "destroying ready and timer tasks must release their frame slabs");
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_mpmc_chan_t* channel;
    int64_t received;
    int* destroyed;
} channel_parked_coro;

static void channel_parked_coro_resume(void* handle) {
    channel_parked_coro* task = handle;
    require(keel_sl_chan_recv_arm((intptr_t)task->channel,
                                 (intptr_t)&task->received) == KEEL_SL_PENDING,
            "channel receiver must park");
}

static void channel_parked_coro_destroy(void* handle) {
    channel_parked_coro* task = handle;
    ++*task->destroyed;
    free(task);
}

static void test_scheduler_destroy_cancels_channel_wait(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int destroyed = 0;
    keel_mpmc_chan_t* channel = keel_mpmc_chan_create(0);
    require(channel != NULL, "unbuffered channel creation failed");
    channel_parked_coro* task = malloc(sizeof(*task));
    require(task != NULL, "channel-parked coroutine allocation failed");
    *task = (channel_parked_coro){
        channel_parked_coro_resume, channel_parked_coro_destroy, channel, 0, &destroyed};
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, coro_entry, task) == KEEL_SPAWN_OK,
            "channel-parked task spawn failed");
    const int64_t arm_deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "receiver must be parked on the channel");

    keel_sl_sched_destroy(sched);
    require(destroyed == 1,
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

static void test_negative_sleep_status(void) {
    require(keel_sl_sleep_try(-1) == KEEL_IO_OTHER,
            "negative sleep try must return KEEL_IO_OTHER");
    require(keel_sl_sleep_arm(-1) == KEEL_IO_OTHER,
            "negative sleep arm must return KEEL_IO_OTHER");
}

// 5. manager shutdown drains unmanaged native work

static void native_manager_task(void* arg) {
    int* completed = arg;
    ++*completed;
}

static void test_manager_destroy_drains_native_tasks(void) {
    int completed = 0;
    const int64_t manager = keel_vthread_local_create(0);
    require(manager != 0, "local vthread manager creation failed");
    require(keel_vthread_spawn_native(manager, native_manager_task, &completed) == KEEL_SPAWN_OK,
            "native manager task spawn failed");
    keel_vthread_destroy(manager);
    require(completed == 1, "manager destroy must drain native tasks first");
}

// 6. 10,000 concurrent sleeping tasks + switched-resume ABI

typedef struct {
    // Must stay first: keel_sl_coro_step/destroy read these as the LLVM
    // switched-resume ABI words {resume, destroy}.
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    void* frame;
    int stage;
    int* completed;
} sleep_task;

static void* sleep_entry(void* arg) {
    sleep_task* task = arg;
    // Exercise the per-task slab from inside a live stackless task.
    task->frame = keel_async_frame_alloc(64);
    return task;
}

static void sleep_resume(void* handle) {
    sleep_task* task = handle;
    if (task->stage == 0) {
        task->stage = 1;
        keel_sl_sleep_arm(50000);
        return;
    }
    keel_async_frame_free(task->frame, 64);
    task->frame = NULL;
    task->resume = NULL;
    ++*task->completed;
}

static void sleep_destroy(void* handle) {
    free(handle);
}

static void test_ten_thousand_sleeping_tasks(void) {
    enum { task_count = 10000 };
    const keel_sl_stats_t before = keel_sl_global_stats();
    int completed = 0;

    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    for (int i = 0; i < task_count; ++i) {
        sleep_task* task = malloc(sizeof(*task));
        require(task != NULL, "sleep coroutine allocation failed");
        *task = (sleep_task){sleep_resume, sleep_destroy, NULL, 0, &completed};
        require(keel_sl_sched_spawn(sched, sleep_entry, task) == KEEL_SPAWN_OK,
                "sleep task spawn failed");
    }
    const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(10000000000);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1, "sleeping tasks did not drain");
    require(completed == task_count, "not all stackless tasks woke and completed");

    const keel_sl_stats_t stats = keel_sl_sched_stats(sched);
    require(stats.spawned == task_count, "scheduler must count 10,000 spawned tasks");
    require(stats.completed == task_count, "scheduler must count 10,000 completed tasks");
    require(stats.active == 0, "scheduler must have no active tasks after draining");
    require(stats.suspends >= task_count, "each task must have recorded its sleep arm");
    keel_sl_sched_destroy(sched);

    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.frame_bytes_live == before.frame_bytes_live,
            "per-task slabs must release all live frame bytes");
    require(after.frame_bytes_peak > before.frame_bytes_peak,
            "10,000 sleeping tasks must allocate real coroutine frames");
    require(after.frame_bytes_peak / task_count < 1024,
            "stackless tasks must stay under 1 KiB of live frame bytes each");
}

#if !defined(_WIN32)
typedef struct {
    int status;
    char* out;
    char* err;
    size_t out_size;
} process_result;

extern char** environ;

static process_result run_process(char* const args[]) {
    FILE* out = tmpfile();
    FILE* err = tmpfile();
    require(out != NULL && err != NULL, "cannot create process output captures");

    posix_spawn_file_actions_t actions;
    require(posix_spawn_file_actions_init(&actions) == 0, "cannot initialize spawn actions");
    require(posix_spawn_file_actions_adddup2(&actions, fileno(out), STDOUT_FILENO) == 0 &&
                posix_spawn_file_actions_adddup2(&actions, fileno(err), STDERR_FILENO) == 0,
            "cannot redirect process output");
    pid_t child;
    const int spawn_error = posix_spawnp(&child, args[0], &actions, NULL, args, environ);
    posix_spawn_file_actions_destroy(&actions);

    process_result result = {.status = 127};
    if (spawn_error == 0) {
        int status;
        pid_t waited;
        do {
            waited = waitpid(child, &status, 0);
        } while (waited < 0 && errno == EINTR);
        require(waited == child, "waitpid failed for %s", args[0]);
        if (WIFEXITED(status)) result.status = WEXITSTATUS(status);
        else if (WIFSIGNALED(status)) result.status = 128 + WTERMSIG(status);
    } else {
        fprintf(err, "cannot start %s: %s\n", args[0], strerror(spawn_error));
    }
    result.out = read_capture(out, &result.out_size);
    result.err = read_capture(err, NULL);
    return result;
}

static void free_process_result(process_result result) {
    free(result.out);
    free(result.err);
}

typedef struct {
    char* directory;
    char* path;
} temp_source;

static temp_source write_temp_source(const char* stem, const char* source) {
    const char* tmp = getenv("TMPDIR");
    if (tmp == NULL || *tmp == '\0') tmp = "/tmp";
    const size_t dir_size = strlen(tmp) + sizeof("/keel-stackless-XXXXXX");
    char* dir = malloc(dir_size);
    require(dir != NULL, "temporary directory path allocation failed");
    snprintf(dir, dir_size, "%s/keel-stackless-XXXXXX", tmp);
    require(mkdtemp(dir) != NULL, "cannot create temporary source directory: %s", dir);

    const size_t path_size = strlen(dir) + strlen(stem) + sizeof("/.keel");
    char* path = malloc(path_size);
    require(path != NULL, "temporary source path allocation failed");
    snprintf(path, path_size, "%s/%s.keel", dir, stem);
    FILE* output = fopen(path, "wb");
    require(output != NULL, "cannot open temporary Keel source: %s", path);
    const int written = fputs(source, output);
    const int closed = fclose(output);
    require(written != EOF && closed == 0, "failed to write temporary Keel source");
    return (temp_source){.directory = dir, .path = path};
}

static void remove_temp_source(temp_source source) {
    require(remove(source.path) == 0, "cannot remove temporary Keel source: %s", source.path);
    require(rmdir(source.directory) == 0, "cannot remove source directory: %s", source.directory);
    free(source.path);
    free(source.directory);
}

static void require_stackless_stats(const process_result* result) {
    require(strstr(result->err, "stackless spawned=") != NULL,
            "stackless run must report statistics");
    require(strstr(result->err, "spawned=1 ") != NULL,
            "exactly one root must be lowered; the CoMutex root stays stackful");
    require(strstr(result->err, "suspends=4 ") != NULL,
            "spilled child and nested awaits must record four suspensions");
    const char* peak_pos = strstr(result->err, "peak=");
    require(peak_pos != NULL, "stackless run must report frame peak bytes");
    const char* peak_value = peak_pos + strlen("peak=");
    char* peak_end;
    errno = 0;
    const intmax_t peak = strtoimax(peak_value, &peak_end, 10);
    require(peak_end != peak_value && errno != ERANGE && peak <= INT64_MAX,
            "invalid stackless frame peak: %s", peak_value);
    require(peak > KEEL_ASYNC_FRAME_INITIAL,
            "the regression fixture must spill past the 512 B base slab chunk");
}

static void test_end_to_end_parity(char* compiler, char* fixture) {
    static const struct {
        char* opt;
        char* coro_option;
        bool stackless;
    } modes[] = {
        {"-O0", "--coro-mode=stackful", false},
        {"-O0", "--coro-mode=stackless", true},
        {"-O0", "--coro-mode=auto", false},
        {"-O3", "--coro-mode=stackful", false},
        {"-O3", "--coro-mode=stackless", true},
        {"-O3", "--coro-mode=auto", true},
    };
    char* expected_stdout = NULL;
    size_t expected_size = 0;
    for (size_t i = 0; i < sizeof(modes) / sizeof(modes[0]); ++i) {
        char* const args[] = {compiler, "run", modes[i].opt, modes[i].coro_option, fixture, NULL};
        process_result result = run_process(args);
        require(result.status == 0, "%s %s failed:\n%s", modes[i].opt, modes[i].coro_option,
                result.err);
        require(strstr(result.out, "result=99655") != NULL,
                "%s %s produced the wrong logical result:\n%s", modes[i].opt, modes[i].coro_option,
                result.out);
        if (expected_stdout == NULL) {
            expected_stdout = result.out;
            expected_size = result.out_size;
            result.out = NULL;
        } else {
            require(result.out_size == expected_size &&
                        memcmp(result.out, expected_stdout, expected_size) == 0,
                    "%s %s stdout differs from the stackful baseline", modes[i].opt,
                    modes[i].coro_option);
        }
        if (modes[i].stackless) require_stackless_stats(&result);
        free_process_result(result);
    }
    free(expected_stdout);
}

static void test_conservative_fallback(char* compiler) {
    static const struct {
        const char* stem;
        const char* marker;
        const char* source;
    } cases[] = {
        {
            "fallback-indirect",
            "fallback indirect ok",
            "package fallback_indirect\n"
            "import std.task.{TaskMgr, SpawnErr}\n"
            "extern \"c\" fn keel_sl_stats_spawned() -> i64\n"
            "fn plus_one(value: i64) -> i64 { return value + 1 }\n"
            "fn main() -> i64 {\n"
            "    let mgr = TaskMgr.isolated(1, 4)\n"
            "    defer mgr.destroy()\n"
            "    let callback: fn(i64) -> i64 = plus_one\n"
            "    let bias = 40\n"
            "    let closure = move || { return bias + 1 }\n"
            "    mgr.spawn(move || {\n"
            "        assert_eq(callback(0) + closure(), 42)\n"
            "    }) catch |_| { assert_eq(0, 1) }\n"
            "    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)\n"
            "    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)\n"
            "    eprintln(\"fallback indirect ok\")\n"
            "    return 0\n"
            "}\n",
        },
        {
            "fallback-scopes",
            "fallback scopes ok",
            "package fallback_scopes\n"
            "import std.mem.{ArenaMgr}\n"
            "import std.task.{TaskMgr, SpawnErr}\n"
            "extern \"c\" fn keel_sl_stats_spawned() -> i64\n"
            "const REQUEST: Key[i64] = Key[i64] {}\n"
            "struct Box { value: i64 }\n"
            "fn scoped(arena: ArenaMgr) -> i64 {\n"
            "    let value = with (mem: arena) {\n"
            "        let item = new Box { value: 7 }\n"
            "        item.value\n"
            "    }\n"
            "    return value\n"
            "}\n"
            "fn main() -> i64 {\n"
            "    let mgr = TaskMgr.isolated(1, 4)\n"
            "    defer mgr.destroy()\n"
            "    mgr.spawn(move || {\n"
            "        let arena = ArenaMgr.create(4096)\n"
            "        defer arena.destroy()\n"
            "        let mem_value = scoped(arena)\n"
            "        let ctx_value = with (REQUEST: 5) {\n"
            "            context.get(REQUEST) orelse 0\n"
            "        }\n"
            "        assert_eq(mem_value + ctx_value, 12)\n"
            "    }) catch |_| { assert_eq(0, 1) }\n"
            "    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)\n"
            "    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)\n"
            "    eprintln(\"fallback scopes ok\")\n"
            "    return 0\n"
            "}\n",
        },
        {
            "fallback-err",
            "fallback err ok",
            "package fallback_err\n"
            "import std.task.{TaskMgr, SpawnErr}\n"
            "import std.err.{ServiceErrMgr}\n"
            "extern \"c\" fn keel_sl_stats_spawned() -> i64\n"
            "fn main() -> i64 {\n"
            "    let mgr = TaskMgr.isolated(1, 4)\n"
            "    defer mgr.destroy()\n"
            "    mgr.spawn(move || {\n"
            "        let err_mgr = ServiceErrMgr.create()\n"
            "        defer err_mgr.destroy()\n"
            "        with (err: err_mgr) {\n"
            "            assert_msg(false, \"handled\")\n"
            "        }\n"
            "        assert_eq(err_mgr.trap_count(), 1)\n"
            "    }) catch |_| { assert_eq(0, 1) }\n"
            "    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)\n"
            "    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)\n"
            "    eprintln(\"fallback err ok\")\n"
            "    return 0\n"
            "}\n",
        },
        {
            "fallback-blocking",
            "fallback blocking ok",
            "package fallback_blocking\n"
            "import std.task.{TaskMgr, SpawnErr}\n"
            "import std.sync.{CoMutex}\n"
            "extern \"c\" fn keel_sl_stats_spawned() -> i64\n"
            "fn main() -> i64 {\n"
            "    let mgr = TaskMgr.isolated(1, 4)\n"
            "    defer mgr.destroy()\n"
            "    let mutex = CoMutex.create()\n"
            "    defer mutex.destroy()\n"
            "    mgr.spawn(move || {\n"
            "        mutex.lock()\n"
            "        mutex.unlock()\n"
            "    }) catch |_| { assert_eq(0, 1) }\n"
            "    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)\n"
            "    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)\n"
            "    eprintln(\"fallback blocking ok\")\n"
            "    return 0\n"
            "}\n",
        },
    };

    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i) {
        const temp_source source = write_temp_source(cases[i].stem, cases[i].source);
        char* const args[] = {compiler, "run", "-O3", "--coro-mode=auto", source.path, NULL};
        const process_result result = run_process(args);
        remove_temp_source(source);
        require(result.status == 0, "%s must stay on the stackful fallback cleanly:\n%s",
                cases[i].stem, result.err);
        require(strstr(result.err, cases[i].marker) != NULL,
                "%s did not run to completion", cases[i].stem);
        free_process_result(result);
    }
}

static void test_nested_child_cleanup_ir(char* compiler) {
    static const char source_text[] =
        "package nested_cleanup\n"
        "import std.io.{Reactor, IoErr}\n"
        "import std.task.{TaskMgr, SpawnErr}\n"
        "fn child(reactor: Reactor, value: i64) -> i64 {\n"
        "    match reactor.sleep_ns(5000000000) {\n"
        "        Ok(_) => {},\n"
        "        Err(_) => {},\n"
        "    }\n"
        "    return value + 1\n"
        "}\n"
        "fn parent(reactor: Reactor) -> i64 {\n"
        "    return child(reactor, 41)\n"
        "}\n"
        "fn main() -> i64 {\n"
        "    let mgr = TaskMgr.isolated(1, 4)\n"
        "    defer mgr.destroy()\n"
        "    let reactor = Reactor.create()\n"
        "    defer reactor.destroy()\n"
        "    mgr.spawn(move || {\n"
        "        assert_eq(parent(reactor), 42)\n"
        "    }) catch |_| { assert_eq(0, 1) }\n"
        "    assert_eq(if mgr.join(0) { 1 } else { 0 }, 1)\n"
        "    return 0\n"
        "}\n";
    const temp_source source = write_temp_source("nested-cleanup", source_text);
    char* const args[] = {compiler, "check", source.path, "--emit-llvm", "-O3",
                          "--coro-mode=stackless", NULL};
    const process_result result = run_process(args);
    remove_temp_source(source);
    require(result.status == 0, "nested cleanup IR emission failed:\n%s", result.err);

    const char* cleanup = strstr(result.out, "sl.await.keel_fn_child.cleanup:");
    require(cleanup != NULL, "nested child cleanup block is missing");
    char* function_end = strstr(cleanup, "\n}");
    require(function_end != NULL, "nested child cleanup function is truncated");
    *function_end = '\0';
    require(strstr(cleanup, "sl.child.abort") != NULL &&
                strstr(cleanup, "keel_sl_coro_destroy") != NULL,
            "destroying a suspended parent must destroy its nested child first");
    free_process_result(result);
}
#endif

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
        test_end_to_end_parity(argv[1], argv[2]);
        test_conservative_fallback(argv[1]);
        test_nested_child_cleanup_ir(argv[1]);
    } else {
        fprintf(stderr, "stackless e2e parity skipped: expected <keelc> <fixture>\n");
    }
#else
    (void)argc;
    (void)argv;
#endif
    puts("stackless coroutine tests passed");
    return 0;
}
