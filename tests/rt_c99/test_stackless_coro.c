/*
 * Assertion map from tests/test_stackless_coro.cpp, in main's execution order.
 * Each test_* function maps to its namesake in the C++ file. Assertions in
 * backtrace_entry, parked_coro_resume and channel_parked_coro_resume stay in
 * those callbacks. The three trivial entry callbacks share coro_entry.
 *
 * The completed-poll LLVM assertions run in test_cgu_codegen.py.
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
 * - With <kova> <fixture> on POSIX, run the six demo modes, compare stdout and
 *   check stackless stats. Run the four auto-mode fallbacks and inspect the
 *   nested child cleanup IR using the original embedded Keel sources.
 *
 * Compile this file as C99 and link with keel_rt. Run without arguments for
 * the runtime checks or pass the compiler and fixture for
 * the full suite. The CTest preset uses a TMPDIR under the checkout so
 * temporary Keel sources pick up that checkout's standard library.
 */
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "kova/runtime/rt_stackless.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_types.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if !defined(_WIN32)
#include <errno.h>
#include <pthread.h>
#include <time.h>
#include <spawn.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

uint64_t keel_monotonic_now_ns(void);
uint64_t kova_core_os_thread_id(void);
int32_t kova_sl_local_step(keel_sl_sched_t* sched);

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
    keel_reactor_t* reactor;
    keel_cancel_state_t* token;
    keel_reactor_timer_t* timer;
    int* destroyed;
} parked_coro;

static void parked_coro_resume(void* handle) {
    parked_coro* task = handle;
    require(keel_sl_reactor_sleep_arm((intptr_t)task->reactor, INT64_C(5000000000),
                                     (intptr_t)task->token, &task->timer) == KEEL_SL_PENDING,
            "parked task must arm a reactor timer");
}

static void parked_coro_destroy(void* handle) {
    parked_coro* task = handle;
    keel_reactor_timer_release(task->timer);
    ++*task->destroyed;
    free(task);
}

static parked_coro* make_parked_coro(keel_reactor_t* reactor, keel_cancel_state_t* token,
                                    int* destroyed) {
    parked_coro* task = malloc(sizeof(*task));
    require(task != NULL, "parked coroutine allocation failed");
    *task = (parked_coro){parked_coro_resume, parked_coro_destroy, reactor, token, NULL, destroyed};
    return task;
}

static void test_scheduler_destroy_releases_parked_task(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int destroyed = 0;
    keel_reactor_t* reactor = keel_reactor_create();
    require(reactor != NULL, "reactor creation failed");
    keel_cancel_state_t token;
    keel_cancel_init(&token, NULL, 0);
    parked_coro* task = make_parked_coro(reactor, &token, &destroyed);
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, coro_entry, task) == KEEL_SPAWN_OK,
            "parked task spawn failed");
    const int64_t arm_deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "five-second sleep must still be parked");
    keel_sl_sched_destroy(sched);
    keel_cancel_trigger(&token);
    keel_reactor_destroy(reactor);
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

// Internal compiler ABI, exercised without a frontend-generated wrapper.
void keel_sl_cleanup_claim(void);
void keel_sl_cleanup_enter(void);
void keel_sl_cleanup_leave(void);
void keel_sl_cleanup_finish(void);

#if !defined(_WIN32)
static void pending_cleanup_resume(void* handle) {
    ready_coro* task = handle;
    ++*task->resumed;
    keel_sl_cleanup_claim();
    keel_sl_cleanup_enter();
    require(keel_sl_sleep_arm(INT64_C(5000000000)) == KEEL_IO_OK, "cleanup timer arm failed");
}

static void pending_cleanup_destroy(void* handle) {
    (void)handle;
    _Exit(17); // The raw destroy callback must never be reached.
}

static void test_pending_cleanup_rejects_raw_destroy(void) {
    FILE* capture = tmpfile();
    require(capture != NULL, "cleanup stderr capture");
    const pid_t child = fork();
    require(child >= 0, "fork pending cleanup");
    if (child == 0) {
        require(dup2(fileno(capture), STDERR_FILENO) >= 0, "redirect cleanup stderr");
        int resumed = 0;
        ready_coro task = {pending_cleanup_resume, pending_cleanup_destroy, &resumed};
        keel_sl_sched_t* sched = keel_sl_sched_create_local(1);
        require(sched && keel_sl_sched_spawn(sched, coro_entry, &task) == KEEL_SPAWN_OK, "cleanup spawn");
        const int64_t until = (int64_t)keel_monotonic_now_ns() + INT64_C(50000000);
        require(!keel_sl_sched_wait_idle(sched, until) && resumed == 1, "expected pending cleanup");
        keel_sl_sched_destroy(sched);
        _Exit(18);
    }
    int status = 0;
    require(waitpid(child, &status, 0) == child, "pending cleanup waitpid");
    char* diagnostic = read_capture(capture, NULL);
    require(WIFEXITED(status) && WEXITSTATUS(status) == 101 &&
            strstr(diagnostic, "pending cleanup requires cooperative drain") != NULL,
            "expected drain guard, got %d: %s", status, diagnostic);
    free(diagnostic);
}

static void* close_reactor(void* reactor) {
    keel_reactor_destroy(reactor);
    return NULL;
}
#endif

static void test_scheduler_destroy_drains_ready_and_timer_tasks(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int destroyed = 0;
    int ready_resumed = 0;
    ready_coro ready_task = {ready_coro_resume, ready_coro_destroy, &ready_resumed};
    keel_reactor_t* reactor = keel_reactor_create();
    require(reactor != NULL, "reactor creation failed");
    parked_coro* timer_task = make_parked_coro(reactor, NULL, &destroyed);
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(sched != NULL, "local scheduler creation failed");
    require(keel_sl_sched_spawn(sched, coro_entry, timer_task) == KEEL_SPAWN_OK,
            "timer task spawn failed");
    const int64_t arm_deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000);
    require(keel_sl_sched_wait_idle(sched, arm_deadline) == 0,
            "five-second sleep must remain timer-parked");

    require(keel_sl_sched_spawn(sched, coro_entry, &ready_task) == KEEL_SPAWN_OK,
            "ready task spawn failed");
#if !defined(_WIN32)
    pthread_t closer;
    require(pthread_create(&closer, NULL, close_reactor, reactor) == 0, "start reactor close");
    keel_sl_sched_destroy(sched);
    require(pthread_join(closer, NULL) == 0, "join reactor close");
#else
    keel_sl_sched_destroy(sched);
    keel_reactor_destroy(reactor);
#endif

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
    keel_reactor_t* reactor;
    keel_cancel_state_t* token;
    int64_t ns;
    bool release_on_destroy;
    bool pin_on_arm;
    keel_reactor_timer_t* timer;
    keel_atomic_i64_t* armed;
    keel_atomic_i64_t* destroyed;
} immediate_destroy_sleep_coro;

static void immediate_destroy_sleep_resume(void* handle) {
    immediate_destroy_sleep_coro* task = handle;
    if (task->pin_on_arm && task->timer == NULL) {
        keel_sl_pin_current();
    }
    const int32_t status = task->timer
        ? keel_sl_reactor_sleep_poll(&task->timer)
        : keel_sl_reactor_sleep_arm((intptr_t)task->reactor, task->ns,
                                    (intptr_t)task->token, &task->timer);
    if (status == KEEL_SL_PENDING) {
        if (task->armed != NULL) {
            keel_atomic_i64_fetch_add(task->armed, 1, KEEL_MEM_RELEASE);
        }
        return;
    }
    task->resume = NULL;
}

static void immediate_destroy_sleep_destroy(void* handle) {
    immediate_destroy_sleep_coro* task = handle;
    if (task->release_on_destroy) {
        require(task->timer == NULL,
                "scheduler destroy must clear pending reactor timer slot before coro destroy");
        keel_reactor_timer_release(task->timer);
    }
    keel_atomic_i64_fetch_add(task->destroyed, 1, KEEL_MEM_RELEASE);
    free(task);
}

static immediate_destroy_sleep_coro* make_immediate_destroy_sleep_coro(
    keel_reactor_t* reactor, keel_cancel_state_t* token, int64_t ns,
    bool release_on_destroy, bool pin_on_arm, keel_atomic_i64_t* armed,
    keel_atomic_i64_t* destroyed) {
    immediate_destroy_sleep_coro* task = malloc(sizeof(*task));
    require(task != NULL, "immediate destroy sleep coroutine allocation failed");
    *task = (immediate_destroy_sleep_coro){
        immediate_destroy_sleep_resume,
        immediate_destroy_sleep_destroy,
        reactor,
        token,
        ns,
        release_on_destroy,
        pin_on_arm,
        NULL,
        armed,
        destroyed,
    };
    return task;
}

static void test_scheduler_destroy_drains_reactor_sleep_immediately(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    keel_reactor_t* reactor = keel_reactor_create();
    require(reactor != NULL, "reactor creation failed");

    for (int iter = 0; iter < 64; ++iter) {
        keel_cancel_state_t token;
        keel_cancel_init(&token, NULL, 0);
        keel_atomic_i64_t armed = {0};
        keel_atomic_i64_t destroyed = {0};

        /* Local scheduler: park both no-release and release-in-destroy coroutines,
         * then destroy the scheduler immediately before reactor cancellation. */
        keel_sl_sched_t* local = keel_sl_sched_create_local(0);
        require(local != NULL, "local scheduler creation failed");
        immediate_destroy_sleep_coro* t0 = make_immediate_destroy_sleep_coro(
            reactor, &token, INT64_C(5000000000), false, false, &armed, &destroyed);
        immediate_destroy_sleep_coro* t1 = make_immediate_destroy_sleep_coro(
            reactor, &token, INT64_C(5000000000), true, true, &armed, &destroyed);
        immediate_destroy_sleep_coro* t2 = make_immediate_destroy_sleep_coro(
            reactor, NULL, INT64_C(100000), false, false, &armed, &destroyed);
        require(keel_sl_sched_spawn(local, coro_entry, t0) == KEEL_SPAWN_OK &&
                    keel_sl_sched_spawn(local, coro_entry, t1) == KEEL_SPAWN_OK &&
                    keel_sl_sched_spawn(local, coro_entry, t2) == KEEL_SPAWN_OK,
                "local immediate-destroy sleep spawn failed");
        /* Step just enough for all three tasks to arm their reactor sleeps, then
         * destroy immediately while timers are pending or racing completion. */
        for (int step = 0; step < 3; ++step) {
            (void)kova_sl_local_step(local);
        }
        keel_sl_sched_destroy(local);
        keel_cancel_trigger(&token);
        require(keel_atomic_i64_load(&destroyed, KEEL_MEM_ACQUIRE) == 3,
                "local immediate destroy must destroy all started sleepers");

        /* Multi-worker scheduler: race immediate destroy against short & long
         * reactor sleeps, covering both pinned (worker retirement) and unpinned tasks. */
        keel_cancel_state_t mt_token;
        keel_cancel_init(&mt_token, NULL, 0);
        keel_atomic_i64_t mt_armed = {0};
        keel_atomic_i64_t mt_destroyed[4] = {{0}, {0}, {0}, {0}};
        immediate_destroy_sleep_coro* mt_tasks[4] = {NULL, NULL, NULL, NULL};
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
        require(sched != NULL, "multi-worker scheduler creation failed");
        for (int j = 0; j < 4; ++j) {
            const int64_t ns = (j % 2 == 0) ? INT64_C(1) : INT64_C(5000000000);
            const bool release_in_destroy = (j >= 2);
            const bool pin_on_arm = (((j + iter) & 1) == 1);
            mt_tasks[j] = make_immediate_destroy_sleep_coro(
                reactor, (j % 2 == 1) ? &mt_token : NULL, ns, release_in_destroy,
                pin_on_arm, &mt_armed, &mt_destroyed[j]);
            require(keel_sl_sched_spawn(sched, coro_entry, mt_tasks[j]) == KEEL_SPAWN_OK,
                    "multi-worker immediate-destroy sleep spawn failed");
        }
        if ((iter & 1) == 1) {
            const uint64_t spin_limit = keel_monotonic_now_ns() + UINT64_C(5000000);
            while (keel_atomic_i64_load(&mt_armed, KEEL_MEM_ACQUIRE) < 2 &&
                   keel_monotonic_now_ns() < spin_limit) {
                /* Wait briefly so workers arm sleeps before destroy. */
            }
        }
        keel_sl_sched_destroy(sched);
        keel_cancel_trigger(&mt_token);
        for (int j = 0; j < 4; ++j) {
            const int64_t count = keel_atomic_i64_load(&mt_destroyed[j], KEEL_MEM_ACQUIRE);
            require(count == 0 || count == 1,
                    "multi-worker task destroyed unexpected count: %" PRId64, count);
            if (count == 0) free(mt_tasks[j]);
        }
    }

    keel_reactor_destroy(reactor);
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "immediate reactor-sleep destroy must restore the global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "immediate reactor-sleep destroy must release all frame slabs");
}

typedef enum {
    MANUAL_RELEASE_FINISH = 0,
    MANUAL_RELEASE_THEN_PARK_DESTROY = 1,
    MANUAL_RELEASE_REARM_SAME_SLOT = 2,
    OVERWRITE_PENDING_SAME_SLOT = 3,
} manual_release_mode_t;

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_reactor_t* reactor;
    manual_release_mode_t mode;
    int step;
    keel_reactor_timer_t* timer;
    keel_reactor_timer_t* backup_timer;
    int32_t final_status;
    int* destroyed;
} manual_release_coro;

static void manual_release_coro_resume(void* handle) {
    manual_release_coro* task = handle;
    if (task->step == 0) {
        const int32_t st = keel_sl_reactor_sleep_arm(
            (intptr_t)task->reactor, INT64_C(5000000000), 0, &task->timer);
        require(st == KEEL_SL_PENDING && task->timer != NULL,
                "initial long reactor sleep must arm");
        task->step = 1;
        /* Yield so we resume immediately while the timer is still pending. */
        require(keel_sl_yield_arm() == KEEL_SL_PENDING, "yield arm must pend");
        return;
    }
    if (task->step == 1) {
        if (task->mode == MANUAL_RELEASE_FINISH) {
            keel_reactor_timer_release(task->timer);
            task->timer = NULL;
            task->final_status = KEEL_IO_OK;
            task->resume = NULL;
            return;
        }
        if (task->mode == MANUAL_RELEASE_THEN_PARK_DESTROY) {
            keel_reactor_timer_release(task->timer);
            task->timer = NULL;
            const int32_t st = keel_sl_reactor_sleep_arm(
                (intptr_t)task->reactor, INT64_C(5000000000), 0, &task->backup_timer);
            require(st == KEEL_SL_PENDING && task->backup_timer != NULL,
                    "backup long reactor sleep must arm");
            task->step = 2;
            return;
        }
        if (task->mode == MANUAL_RELEASE_REARM_SAME_SLOT) {
            keel_reactor_timer_release(task->timer);
            task->timer = NULL;
            require(keel_sl_reactor_sleep_arm((intptr_t)task->reactor, -1, 0, &task->timer) ==
                        KEEL_IO_OTHER &&
                        task->timer == NULL,
                    "re-arm with negative ns after manual release must fail cleanly");
            const int32_t st = keel_sl_reactor_sleep_arm(
                (intptr_t)task->reactor, INT64_C(1000000), 0, &task->timer);
            if (st == KEEL_SL_PENDING) {
                task->step = 2;
                return;
            }
            task->final_status = st;
            task->resume = NULL;
            return;
        }
        /* OVERWRITE_PENDING_SAME_SLOT: re-arm the same slot without manual release. */
        require(keel_sl_reactor_sleep_arm((intptr_t)task->reactor, -1, 0, &task->timer) ==
                    KEEL_IO_OTHER &&
                    task->timer == NULL,
                "negative re-arm on pending slot must drain old timer and clear slot");
        const int32_t st = keel_sl_reactor_sleep_arm(
            (intptr_t)task->reactor, INT64_C(1000000), 0, &task->timer);
        if (st == KEEL_SL_PENDING) {
            task->step = 2;
            return;
        }
        task->final_status = st;
        task->resume = NULL;
        return;
    }
    const int32_t st = keel_sl_reactor_sleep_poll(&task->timer);
    if (st == KEEL_SL_PENDING) return;
    task->final_status = st;
    task->resume = NULL;
}

static void manual_release_coro_destroy(void* handle) {
    manual_release_coro* task = handle;
    require(task->timer == NULL && task->backup_timer == NULL,
            "manual release coro must have cleared timer slots before destroy");
    if (task->mode != MANUAL_RELEASE_THEN_PARK_DESTROY) {
        require(task->final_status == KEEL_IO_OK,
                "manual release coro expected KEEL_IO_OK, got %" PRId32, task->final_status);
    }
    ++*task->destroyed;
    free(task);
}

static void test_reactor_sleep_manual_release_single_owner(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    keel_reactor_t* reactor = keel_reactor_create();
    require(reactor != NULL, "reactor creation failed");

    /* 1. Manual release + normal finish, re-arm same slot, and overwrite pending slot. */
    const manual_release_mode_t finish_modes[3] = {
        MANUAL_RELEASE_FINISH,
        MANUAL_RELEASE_REARM_SAME_SLOT,
        OVERWRITE_PENDING_SAME_SLOT,
    };
    for (int i = 0; i < 3; ++i) {
        int destroyed = 0;
        manual_release_coro* task = malloc(sizeof(*task));
        require(task != NULL, "manual release coro alloc failed");
        *task = (manual_release_coro){
            manual_release_coro_resume, manual_release_coro_destroy, reactor,
            finish_modes[i], 0, NULL, NULL, -1, &destroyed};
        keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
        require(sched != NULL, "local scheduler creation failed");
        require(keel_sl_sched_spawn(sched, coro_entry, task) == KEEL_SPAWN_OK,
                "manual release task spawn failed");
        const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(2000000000);
        require(keel_sl_sched_wait_idle(sched, deadline) == 1,
                "manual release task must complete cleanly");
        keel_sl_sched_destroy(sched);
        require(destroyed == 1, "manual release task must be destroyed once");
    }

    /* 2. Manual release of first timer, then park on second timer and immediate destroy. */
    {
        int destroyed = 0;
        manual_release_coro* task = malloc(sizeof(*task));
        require(task != NULL, "manual release park-destroy coro alloc failed");
        *task = (manual_release_coro){
            manual_release_coro_resume, manual_release_coro_destroy, reactor,
            MANUAL_RELEASE_THEN_PARK_DESTROY, 0, NULL, NULL, -1, &destroyed};
        keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
        require(sched != NULL, "local scheduler creation failed");
        require(keel_sl_sched_spawn(sched, coro_entry, task) == KEEL_SPAWN_OK,
                "manual release park-destroy task spawn failed");
        require(kova_sl_local_step(sched) == 1, "step 1 arm+yield");
        require(kova_sl_local_step(sched) == 1, "step 2 manual release + park backup");
        keel_sl_sched_destroy(sched);
        require(destroyed == 1, "park-destroy task must be destroyed once");
    }

    keel_reactor_destroy(reactor);
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "manual release tests must restore global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "manual release tests must release all frame slabs");
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_reactor_t* reactor;
    int64_t ns1;
    int64_t ns2;
    bool pin_on_arm;
    bool yield_after_both;
    bool yielded;
    bool armed_both;
    bool done1;
    bool done2;
    int32_t status1;
    int32_t status2;
    int resumes;
    keel_reactor_timer_t* timer1;
    keel_reactor_timer_t* timer2;
    keel_atomic_i64_t* armed_counter;
    keel_atomic_i64_t* destroyed;
} dual_timer_coro;

static void dual_timer_coro_resume(void* handle) {
    dual_timer_coro* task = handle;
    ++task->resumes;
    if (!task->armed_both) {
        if (task->pin_on_arm) {
            keel_sl_pin_current();
        }
        const int32_t s1 = keel_sl_reactor_sleep_arm(
            (intptr_t)task->reactor, task->ns1, 0, &task->timer1);
        if (s1 != KEEL_SL_PENDING) {
            task->done1 = true;
            task->status1 = s1;
        }
        const int32_t s2 = keel_sl_reactor_sleep_arm(
            (intptr_t)task->reactor, task->ns2, 0, &task->timer2);
        if (s2 != KEEL_SL_PENDING) {
            task->done2 = true;
            task->status2 = s2;
        }
        task->armed_both = true;
        if (task->armed_counter != NULL) {
            keel_atomic_i64_fetch_add(task->armed_counter, 1, KEEL_MEM_RELEASE);
        }
        if (!task->done1 || !task->done2) {
            return;
        }
    }
    if (!task->done1) {
        const int32_t s1 = keel_sl_reactor_sleep_poll(&task->timer1);
        require(s1 != KEEL_IO_OTHER,
                "first timer slot must not be clobbered by second timer arm");
        if (s1 != KEEL_SL_PENDING) {
            task->done1 = true;
            task->status1 = s1;
        }
    }
    if (!task->done2) {
        const int32_t s2 = keel_sl_reactor_sleep_poll(&task->timer2);
        require(s2 != KEEL_IO_OTHER,
                "second timer slot must remain valid during concurrent sleep");
        if (s2 != KEEL_SL_PENDING) {
            task->done2 = true;
            task->status2 = s2;
        }
    }
    if (!task->done1 || !task->done2) {
        return;
    }
    if (task->yield_after_both && !task->yielded) {
        task->yielded = true;
        require(keel_sl_yield_arm() == KEEL_SL_PENDING, "post-dual yield must pend");
        return;
    }
    task->resume = NULL;
}

static void dual_timer_coro_destroy(void* handle) {
    dual_timer_coro* task = handle;
    require(task->timer1 == NULL && task->timer2 == NULL,
            "dual timer coro must have both timer slots cleared before destroy");
    if (task->yield_after_both) {
        require(task->done1 && task->done2, "dual timer coro did not complete both timers");
        require(task->status1 == KEEL_IO_OK && task->status2 == KEEL_IO_OK,
                "dual timer coro expected KEEL_IO_OK for both slots, got %" PRId32 "/%" PRId32,
                task->status1, task->status2);
        require(task->yielded, "dual timer coro did not complete post-timer yield");
        require(task->resumes < 64,
                "dual timer coro busy-spun instead of parking: %d resumes", task->resumes);
    }
    keel_atomic_i64_fetch_add(task->destroyed, 1, KEEL_MEM_RELEASE);
    free(task);
}

static void test_reactor_sleep_multiple_slots_same_task(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    keel_reactor_t* reactor = keel_reactor_create();
    require(reactor != NULL, "reactor creation failed");

    /* 1. Single task arms two concurrent timers (short + longer), polls both to KEEL_IO_OK
     *    without busy-spinning, and verifies post-completion yield works cleanly. */
    for (int mode = 0; mode < 2; ++mode) {
        keel_atomic_i64_t destroyed = {0};
        dual_timer_coro* task = malloc(sizeof(*task));
        require(task != NULL, "dual timer coro alloc failed");
        *task = (dual_timer_coro){
            dual_timer_coro_resume,
            dual_timer_coro_destroy,
            reactor,
            INT64_C(2000000),
            (mode == 0) ? INT64_C(15000000) : INT64_C(2000000),
            (mode == 1),
            true,
            false,
            false,
            false,
            false,
            -1,
            -1,
            0,
            NULL,
            NULL,
            NULL,
            &destroyed,
        };
        keel_sl_sched_t* sched = (mode == 0)
            ? keel_sl_sched_create_local(0)
            : keel_sl_sched_create(2, 0);
        require(sched != NULL, "dual timer scheduler creation failed");
        require(keel_sl_sched_spawn(sched, coro_entry, task) == KEEL_SPAWN_OK,
                "dual timer spawn failed");
        const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(2000000000);
        require(keel_sl_sched_wait_idle(sched, deadline) == 1,
                "dual timer task must complete within deadline");
        keel_sl_sched_destroy(sched);
        require(keel_atomic_i64_load(&destroyed, KEEL_MEM_ACQUIRE) == 1,
                "dual timer task must be destroyed once");
    }

    /* 2. Immediate scheduler destroy while both timer slots are pending (local + multi-worker). */
    for (int iter = 0; iter < 16; ++iter) {
        const bool multi = ((iter & 1) == 1);
        keel_atomic_i64_t armed = {0};
        keel_atomic_i64_t destroyed = {0};
        dual_timer_coro* task = malloc(sizeof(*task));
        require(task != NULL, "dual timer immediate-destroy alloc failed");
        *task = (dual_timer_coro){
            dual_timer_coro_resume,
            dual_timer_coro_destroy,
            reactor,
            INT64_C(5000000000),
            INT64_C(5000000000),
            multi,
            false,
            false,
            false,
            false,
            false,
            -1,
            -1,
            0,
            NULL,
            NULL,
            &armed,
            &destroyed,
        };
        keel_sl_sched_t* sched = multi
            ? keel_sl_sched_create(2, 0)
            : keel_sl_sched_create_local(0);
        require(sched != NULL, "dual timer destroy scheduler creation failed");
        require(keel_sl_sched_spawn(sched, coro_entry, task) == KEEL_SPAWN_OK,
                "dual timer destroy spawn failed");
        if (!multi) {
            require(kova_sl_local_step(sched) == 1, "local step dual timer arm");
        } else {
            const uint64_t spin_limit = keel_monotonic_now_ns() + UINT64_C(5000000);
            while (keel_atomic_i64_load(&armed, KEEL_MEM_ACQUIRE) < 1 &&
                   keel_monotonic_now_ns() < spin_limit) {
            }
        }
        keel_sl_sched_destroy(sched);
        const int64_t count = keel_atomic_i64_load(&destroyed, KEEL_MEM_ACQUIRE);
        require(count == 0 || count == 1, "dual timer destroy unexpected count");
        if (count == 0) free(task);
    }

    keel_reactor_destroy(reactor);
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "dual timer tests must restore global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "dual timer tests must release all frame slabs");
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
    keel_wait_status_t status = 0;
    (void)keel_mpmc_chan_try_send_status(channel, 7, &status);
    keel_mpmc_chan_close(channel);
    keel_mpmc_chan_destroy(channel);

    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "canceling a channel wait must restore the global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "canceling a channel wait must release the task frame slab");
}

typedef struct {
    int64_t id;
    bool inherited;
} task_local_probe_t;

static void* stackless_task_local_probe(void* arg) {
    const task_local_probe_t* probe = arg;
    keel_str_t value;
    const int64_t address = (int64_t)(intptr_t)&value;
    require(keel_task_local_get(probe->id, address) == probe->inherited, "stackless snapshot visibility");
    if (probe->inherited) require(keel_str_eq(value, keel_str_from_static("parent", 6)), "inherited value");
    value = keel_str_from_static("child", 5);
    const int64_t binding = keel_task_local_push(probe->id, address);
    require(keel_task_local_get(probe->id, address), "stackless binding");
    require(keel_str_eq(value, keel_str_from_static("child", 5)), "stackless child value");
    keel_task_local_pop(binding);
    return NULL;
}

static void test_stackless_task_local_snapshot(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create_local(2);
    require(sched != NULL, "stackless scheduler for task locals");
    const int64_t id = keel_task_local_create();
    keel_str_t value = keel_str_from_static("parent", 6);
    const int64_t address = (int64_t)(intptr_t)&value;
    task_local_probe_t first = {id, true};
    task_local_probe_t second = {id, false};
    const int64_t binding = keel_task_local_push(id, address);
    require(keel_sl_sched_spawn(sched, stackless_task_local_probe, &first) == KEEL_SPAWN_OK, "bound spawn");
    keel_task_local_pop(binding);
    require(keel_sl_sched_spawn(sched, stackless_task_local_probe, &second) == KEEL_SPAWN_OK, "unbound spawn");
    require(keel_sl_sched_wait_idle(sched, 0), "stackless task-local children drained");
    require(!keel_task_local_get(id, address), "stackless child bindings did not escape");
    keel_sl_sched_destroy(sched);
}

typedef struct {
    keel_sl_sched_t* target;
    keel_cancel_state_t* inherited;
    int visits;
} cancel_snapshot;

static void* check_snapshot(void* arg) {
    cancel_snapshot* probe = arg;
    require(keel_cancel_current() == probe->inherited, "lost inherited cancellation");
    require(keel_task_is_cancelled(), "lost cancellation after parent destruction");
    ++probe->visits;
    return NULL;
}

static int submit_snapshot(keel_cancel_state_t* cancel, void* arg, int64_t* out) {
    cancel_snapshot* probe = arg;
    probe->inherited = cancel;
    require(keel_sl_sched_spawn(probe->target, check_snapshot, probe) == KEEL_SPAWN_OK,
            "submit snapshot");
    *out = 0;
    return 0;
}

static int drive_snapshot(keel_cancel_state_t* cancel, void* arg, int64_t* out) {
    cancel_snapshot* probe = arg;
    require(keel_cancel_current() == cancel && !keel_task_is_cancelled(), "bad driver scope");
    require(keel_sl_sched_wait_idle(probe->target, 0), "drain snapshot task");
    require(keel_cancel_current() == cancel && !keel_task_is_cancelled(), "polluted driver scope");
    *out = 0;
    return 0;
}

static void test_stackless_cancel_snapshot(void) {
    keel_local_sched_t* scheduler = keel_local_sched_create(2);
    cancel_snapshot probe = {.target = keel_sl_sched_create_local(1)};
    require(scheduler && probe.target, "cancel snapshot setup");
    keel_vscope_t* parent = keel_vscope_create_local(scheduler, NULL, 0);
    require(parent && keel_vscope_spawn(parent, submit_snapshot, &probe) == KEEL_SPAWN_OK,
            "submit snapshot parent");
    require(keel_local_sched_wait_idle(scheduler, 0), "wait for snapshot submit");
    keel_vscope_cancel(parent);
    keel_vscope_destroy(parent);
    // Run the pending task under a distinct, still live ambient scope.
    keel_vscope_t* driver = keel_vscope_create_local(scheduler, NULL, 0);
    require(driver && keel_vscope_spawn(driver, drive_snapshot, &probe) == KEEL_SPAWN_OK,
            "submit snapshot driver");
    require(keel_local_sched_wait_idle(scheduler, 0), "wait for snapshot driver");
    require(probe.visits == 1 && !keel_vscope_join(driver), "snapshot drain");
    keel_vscope_destroy(driver);
    keel_sl_sched_destroy(probe.target);
    keel_local_sched_destroy(scheduler);
}

typedef struct {
    keel_mpmc_chan_t* channel;
    int64_t deadline;
    int64_t sleep_ns;
    bool pin;
    bool timer_only;
    int64_t received;
    int32_t status;
    keel_atomic_i64_t started;
    keel_atomic_i64_t completed;
    keel_atomic_i64_t destroyed;
    keel_atomic_i64_t pin_tid;
    keel_atomic_i64_t destroy_tid;
    keel_atomic_i64_t* started_total;
} m23_retire_arg_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    m23_retire_arg_t* arg;
} m23_retire_frame_t;

static int32_t m23_retire_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m23_retire_frame_t* f = (m23_retire_frame_t*)h;
    m23_retire_arg_t* arg = f->arg;
    if (h->state == 0) {
        h->state = 1;
        if (arg->pin) {
            keel_sl_pin_current();
            keel_atomic_i64_store(&arg->pin_tid, (int64_t)kova_core_os_thread_id(), KEEL_MEM_RELEASE);
        }
        keel_atomic_i64_fetch_add(&arg->started, 1, KEEL_MEM_RELEASE);
        if (arg->started_total != NULL) {
            keel_atomic_i64_fetch_add(arg->started_total, 1, KEEL_MEM_RELEASE);
        }
        if (arg->timer_only) {
            if (keel_sl_sleep_init(ctx, arg->sleep_ns, &arg->status)) {
                return KEEL_POLL_TAILCALL;
            }
        } else {
            if (keel_sl_mpmc_chan_recv_wait_init(ctx, arg->channel, &arg->received, NULL,
                                                 arg->deadline, &arg->status)) {
                return KEEL_POLL_TAILCALL;
            }
        }
    }
    if (arg->pin) {
        require((uint64_t)keel_atomic_i64_load(&arg->pin_tid, KEEL_MEM_ACQUIRE) ==
                    kova_core_os_thread_id(),
                "pinned M23 task resumed on a foreign worker");
    }
    keel_atomic_i64_fetch_add(&arg->completed, 1, KEEL_MEM_RELEASE);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t m23_retire_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m23_retire_frame_t* f = (m23_retire_frame_t*)h;
    m23_retire_arg_t* arg = f->arg;
    keel_atomic_i64_store(&arg->destroy_tid, (int64_t)kova_core_os_thread_id(), KEEL_MEM_RELEASE);
    keel_atomic_i64_fetch_add(&arg->destroyed, 1, KEEL_MEM_RELEASE);
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* m23_retire_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    m23_retire_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "m23 retire frame allocation failed");
    memset(f, 0, sizeof(*f));
    f->arg = (m23_retire_arg_t*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, m23_retire_resume, m23_retire_destroy,
                         "m23_retire", sizeof(*f), flags);
    return &f->hdr;
}

static void spin_until_ns(uint64_t target_ns) {
    while (keel_monotonic_now_ns() < target_ns) {
#if !defined(_WIN32)
        const struct timespec delay = {.tv_nsec = 500000};
        nanosleep(&delay, NULL);
#endif
    }
}

static void test_m23_wait_deadline_shutdown_local(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    keel_mpmc_chan_t* channel = keel_mpmc_chan_create(0);
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(channel != NULL && sched != NULL, "local M23 shutdown setup failed");

    const int64_t far_deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(60000000000);
    m23_retire_arg_t args[4] = {
        {.channel = channel, .deadline = far_deadline, .pin = false, .timer_only = false},
        {.channel = channel, .deadline = far_deadline, .pin = true, .timer_only = false},
        {.channel = channel, .deadline = 0, .pin = false, .timer_only = false},
        {.channel = NULL, .sleep_ns = INT64_C(60000000000), .pin = false, .timer_only = true},
    };
    for (size_t i = 0; i < 4; ++i) {
        require(keel_sl_sched_spawn_frame(sched, m23_retire_init, &args[i], NULL) == KEEL_SPAWN_OK,
                "local M23 shutdown spawn %zu failed", i);
    }

    const int64_t arm_until = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000);
    require(keel_sl_sched_wait_idle(sched, arm_until) == 0,
            "local M23 far-deadline waiters must stay parked");
    for (size_t i = 0; i < 4; ++i) {
        require(keel_atomic_i64_load(&args[i].started, KEEL_MEM_ACQUIRE) == 1,
                "local M23 task %zu did not start", i);
        require(keel_atomic_i64_load(&args[i].destroyed, KEEL_MEM_ACQUIRE) == 0,
                "local M23 task %zu destroyed prematurely", i);
    }

    keel_sl_sched_destroy(sched);
    for (size_t i = 0; i < 4; ++i) {
        require(keel_atomic_i64_load(&args[i].destroyed, KEEL_MEM_ACQUIRE) == 1,
                "local M23 task %zu must be destroyed exactly once", i);
        require(keel_atomic_i64_load(&args[i].completed, KEEL_MEM_ACQUIRE) == 0,
                "local M23 task %zu must not complete during shutdown", i);
        if (args[i].pin) {
            require(keel_atomic_i64_load(&args[i].destroy_tid, KEEL_MEM_ACQUIRE) ==
                        keel_atomic_i64_load(&args[i].pin_tid, KEEL_MEM_ACQUIRE),
                    "pinned local M23 task %zu destroyed on wrong thread", i);
        }
    }

    keel_mpmc_chan_close(channel);
    keel_mpmc_chan_destroy(channel);
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "local M23 shutdown must restore global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "local M23 shutdown must release all frame slabs");
}

static void test_m23_wait_deadline_shutdown_multiworker(void) {
    enum { iterations = 16, task_count = 16 };
    const keel_sl_stats_t before = keel_sl_global_stats();
    for (int iter = 0; iter < iterations; ++iter) {
        keel_mpmc_chan_t* channel = keel_mpmc_chan_create(0);
        keel_sl_sched_t* sched = keel_sl_sched_create(4, 0);
        require(channel != NULL && sched != NULL, "multi-worker M23 shutdown setup failed");

        const int64_t far_deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(60000000000);
        keel_atomic_i64_t started_total = {0};
        m23_retire_arg_t args[task_count];
        memset(args, 0, sizeof(args));
        for (int i = 0; i < task_count; ++i) {
            args[i].started_total = &started_total;
            args[i].pin = (i & 1) != 0;
            if ((i % 4) == 0 || (i % 4) == 1) {
                args[i].channel = channel;
                args[i].deadline = far_deadline;
            } else if ((i % 4) == 2) {
                args[i].channel = channel;
                args[i].deadline = 0;
            } else {
                args[i].timer_only = true;
                args[i].sleep_ns = INT64_C(60000000000);
            }
            require(keel_sl_sched_spawn_frame(sched, m23_retire_init, &args[i], NULL) == KEEL_SPAWN_OK,
                    "multi-worker M23 spawn failed (iter=%d, i=%d)", iter, i);
        }

        const uint64_t wait_limit = keel_monotonic_now_ns() + UINT64_C(5000000000);
        while (keel_atomic_i64_load(&started_total, KEEL_MEM_ACQUIRE) < task_count &&
               keel_monotonic_now_ns() < wait_limit) {
            spin_until_ns(keel_monotonic_now_ns() + UINT64_C(500000));
        }
        require(keel_atomic_i64_load(&started_total, KEEL_MEM_ACQUIRE) == task_count,
                "multi-worker M23 tasks did not all start");
        /* Allow workers to commit PARKED links before concurrent shutdown. */
        require(keel_sl_sched_wait_idle(sched, (int64_t)keel_monotonic_now_ns() + INT64_C(2000000)) == 0,
                "multi-worker M23 far-deadline tasks must remain parked");

        keel_sl_sched_destroy(sched);
        for (int i = 0; i < task_count; ++i) {
            require(keel_atomic_i64_load(&args[i].destroyed, KEEL_MEM_ACQUIRE) == 1,
                    "multi-worker M23 task %d must be destroyed once (iter=%d)", i, iter);
            require(keel_atomic_i64_load(&args[i].completed, KEEL_MEM_ACQUIRE) == 0,
                    "multi-worker M23 task %d must not complete during shutdown", i);
            if (args[i].pin) {
                require(keel_atomic_i64_load(&args[i].destroy_tid, KEEL_MEM_ACQUIRE) ==
                            keel_atomic_i64_load(&args[i].pin_tid, KEEL_MEM_ACQUIRE),
                        "pinned multi-worker M23 task %d destroyed on foreign worker", i);
            }
        }
        keel_mpmc_chan_close(channel);
        keel_mpmc_chan_destroy(channel);
    }

    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "multi-worker M23 shutdown must restore global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "multi-worker M23 shutdown must release all frame slabs");
}

static void test_m23_wait_deadline_local_step(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();

    /* Sub-case A: local step promotes due deadline waiter, then a second step drives it to timeout. */
    {
        keel_mpmc_chan_t* channel = keel_mpmc_chan_create(0);
        keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
        require(channel != NULL && sched != NULL, "local-step resume setup failed");

        const uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(2000000);
        m23_retire_arg_t arg = {.channel = channel, .deadline = (int64_t)deadline, .pin = true};
        require(keel_sl_sched_spawn_frame(sched, m23_retire_init, &arg, NULL) == KEEL_SPAWN_OK,
                "local-step resume spawn failed");
        require(kova_sl_local_step(sched) == 1, "initial local step must run and park task");
        require(keel_atomic_i64_load(&arg.started, KEEL_MEM_ACQUIRE) == 1 &&
                    keel_atomic_i64_load(&arg.completed, KEEL_MEM_ACQUIRE) == 0,
                "task must park on wait-op with deadline");

        spin_until_ns(deadline + UINT64_C(1000000));
        require(kova_sl_local_step(sched) == 1, "due timer step must promote task to ready");
        require(keel_atomic_i64_load(&arg.completed, KEEL_MEM_ACQUIRE) == 0 &&
                    keel_atomic_i64_load(&arg.destroyed, KEEL_MEM_ACQUIRE) == 0,
                "due timer step must respect single-step budget without resuming");

        require(kova_sl_local_step(sched) == 1, "follow-up local step must resume timed-out task");
        require(keel_atomic_i64_load(&arg.completed, KEEL_MEM_ACQUIRE) == 1 &&
                    keel_atomic_i64_load(&arg.destroyed, KEEL_MEM_ACQUIRE) == 1 &&
                    arg.status == KEEL_SYNC_WAIT_TIMED_OUT,
                "timed-out M23 wait-op must complete once with TIMED_OUT (status=%d)", arg.status);
        require(kova_sl_local_step(sched) == 0, "local scheduler must be idle after completion");

        keel_sl_sched_destroy(sched);
        keel_mpmc_chan_close(channel);
        keel_mpmc_chan_destroy(channel);
    }

    /* Sub-case B: local step promotes due deadline waiter, then direct destroy without re-driving. */
    {
        keel_mpmc_chan_t* channel = keel_mpmc_chan_create(0);
        keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
        require(channel != NULL && sched != NULL, "local-step destroy setup failed");

        const uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(2000000);
        m23_retire_arg_t due_arg = {.channel = channel, .deadline = (int64_t)deadline, .pin = false};
        m23_retire_arg_t plain_arg = {.channel = channel, .deadline = 0, .pin = false};
        require(keel_sl_sched_spawn_frame(sched, m23_retire_init, &due_arg, NULL) == KEEL_SPAWN_OK &&
                    keel_sl_sched_spawn_frame(sched, m23_retire_init, &plain_arg, NULL) == KEEL_SPAWN_OK,
                "local-step destroy spawn failed");
        require(kova_sl_local_step(sched) == 1 && kova_sl_local_step(sched) == 1,
                "initial local steps must park both waiters");

        spin_until_ns(deadline + UINT64_C(1000000));
        require(kova_sl_local_step(sched) == 1, "due timer step must promote deadline waiter");
        require(keel_atomic_i64_load(&due_arg.completed, KEEL_MEM_ACQUIRE) == 0 &&
                    keel_atomic_i64_load(&due_arg.destroyed, KEEL_MEM_ACQUIRE) == 0,
                "promoted waiter must not run before direct destroy");

        keel_sl_sched_destroy(sched);
        require(keel_atomic_i64_load(&due_arg.destroyed, KEEL_MEM_ACQUIRE) == 1 &&
                    keel_atomic_i64_load(&due_arg.completed, KEEL_MEM_ACQUIRE) == 0,
                "promoted waiter must be destroyed exactly once on direct destroy");
        require(keel_atomic_i64_load(&plain_arg.destroyed, KEEL_MEM_ACQUIRE) == 1 &&
                    keel_atomic_i64_load(&plain_arg.completed, KEEL_MEM_ACQUIRE) == 0,
                "sibling no-deadline waiter must remain intact and be destroyed once");

        keel_mpmc_chan_close(channel);
        keel_mpmc_chan_destroy(channel);
    }

    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active,
            "local-step M23 tests must restore global active counter");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "local-step M23 tests must release all frame slabs");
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

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    int64_t ns;
    int32_t expected;
    int resumes;
    bool destroyed;
} scheduler_sleep;

static void scheduler_sleep_resume(void* handle) {
    scheduler_sleep* task = handle;
    ++task->resumes;
    const int32_t status = keel_sl_sleep_try(task->ns);
    if (status == KEEL_SL_PENDING) {
        require(task->resumes == 1, "scheduler sleep resumed before its deadline");
        require(keel_sl_sleep_arm(task->ns) == KEEL_IO_OK, "scheduler sleep arm failed");
        return;
    }
    require(status == task->expected, "unexpected scheduler sleep result");
    task->resume = NULL;
}

static void scheduler_sleep_destroy(void* handle) {
    scheduler_sleep* task = handle;
    task->destroyed = true;
}

static void test_scheduler_sleep_boundaries(void) {
    for (int local = 0; local < 2; ++local) {
        keel_sl_sched_t* sched = local ? keel_sl_sched_create_local(0) : keel_sl_sched_create(2, 0);
        require(sched != NULL, "sleep scheduler creation failed");
        scheduler_sleep tasks[] = {
            {scheduler_sleep_resume, scheduler_sleep_destroy, INT64_MAX, KEEL_IO_OK, 0, false},
            {scheduler_sleep_resume, scheduler_sleep_destroy, INT64_MIN, KEEL_IO_OTHER, 0, false},
            {scheduler_sleep_resume, scheduler_sleep_destroy, 0, KEEL_IO_OK, 0, false},
            {scheduler_sleep_resume, scheduler_sleep_destroy, 1, KEEL_IO_OK, 0, false},
        };
        for (size_t i = 0; i < sizeof(tasks) / sizeof(tasks[0]); ++i)
            require(keel_sl_sched_spawn(sched, coro_entry, &tasks[i]) == KEEL_SPAWN_OK, "sleep spawn");
        const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(200000000);
        require(keel_sl_sched_wait_idle(sched, deadline) == 0, "INT64_MAX sleep completed early");
        keel_sl_sched_destroy(sched);
        require(tasks[0].resumes == 1 && tasks[0].resume && tasks[0].destroyed, "long sleep teardown");
        require(tasks[1].resumes == 1 && !tasks[1].resume, "negative sleep must finish immediately");
        require(tasks[2].resumes == 1 && !tasks[2].resume, "zero sleep must finish immediately");
        require(tasks[3].resumes == 2 && !tasks[3].resume, "one-nanosecond sleep must park and wake");
    }
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_reactor_t* reactor;
    keel_cancel_state_t* cancel;
    int64_t ns;
    keel_io_err_t expected;
    keel_atomic_i64_t* completed;
    void* frame;
    keel_reactor_timer_t* timer;
} sleep_task;

static void* sleep_entry(void* arg) {
    sleep_task* task = arg;
    task->frame = keel_async_frame_alloc(64);
    return task;
}

static void sleep_resume(void* handle) {
    sleep_task* task = handle;
    const int32_t status = task->timer
        ? keel_sl_reactor_sleep_poll(&task->timer)
        : keel_sl_reactor_sleep_arm((intptr_t)task->reactor, task->ns,
                                    (intptr_t)task->cancel, &task->timer);
    if (status == KEEL_SL_PENDING) return;
    require(status == (int32_t)task->expected, "unexpected sleep completion (%d, expected %d)",
            status, task->expected);
    keel_async_frame_free(task->frame, 64);
    task->resume = NULL;
    keel_atomic_i64_fetch_add(task->completed, 1, KEEL_MEM_RELAXED);
}

static void sleep_destroy(void* handle) {
    sleep_task* task = handle;
    keel_reactor_timer_release(task->timer);
    free(task);
}

static void spawn_sleep(keel_sl_sched_t* sched, keel_reactor_t* reactor, keel_cancel_state_t* token,
                        int64_t ns, keel_io_err_t expected, keel_atomic_i64_t* completed) {
    sleep_task* task = malloc(sizeof(*task));
    require(task != NULL, "sleep coroutine allocation failed");
    *task = (sleep_task){sleep_resume, sleep_destroy, reactor, token, ns, expected, completed, NULL, NULL};
    require(keel_sl_sched_spawn(sched, sleep_entry, task) == KEEL_SPAWN_OK, "sleep task spawn failed");
}

static void test_reactor_sleep_results(void) {
    const int64_t second = INT64_C(1000000000);
    keel_reactor_t* reactor = keel_reactor_create();
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(reactor && sched, "reactor or scheduler creation failed");
    keel_atomic_i64_t completed = {0};
    keel_cancel_state_t canceled, expired, active;
    keel_cancel_init(&canceled, NULL, 0);
    keel_cancel_trigger(&canceled);
    keel_cancel_init(&expired, NULL, 1);
    keel_cancel_init(&active, NULL, 0);
    spawn_sleep(sched, reactor, &canceled, -1, KEEL_IO_OTHER, &completed);
    spawn_sleep(sched, NULL, &canceled, 0, KEEL_IO_OTHER, &completed);
    spawn_sleep(sched, NULL, NULL, second, KEEL_IO_OTHER, &completed);
    spawn_sleep(sched, reactor, &canceled, 0, KEEL_IO_CANCELED, &completed);
    spawn_sleep(sched, reactor, &canceled, second, KEEL_IO_CANCELED, &completed);
    spawn_sleep(sched, reactor, &expired, 0, KEEL_IO_WOULD_BLOCK, &completed);
    spawn_sleep(sched, reactor, NULL, 0, KEEL_IO_OK, &completed);
    spawn_sleep(sched, reactor, &active, 10 * second, KEEL_IO_CANCELED, &completed);
    spawn_sleep(sched, reactor, NULL, 10 * second, KEEL_IO_CLOSED, &completed);
    const int64_t now = (int64_t)keel_monotonic_now_ns();
    require(keel_sl_sched_wait_idle(sched, now + 5000000) == 0 && keel_atomic_i64_load(&completed, KEEL_MEM_RELAXED) == 7,
            "cancelable and closing sleeps must still be pending");
    keel_cancel_trigger(&active);
    keel_reactor_destroy(reactor);
    require(keel_sl_sched_wait_idle(sched, now + 5 * second) == 1 && keel_atomic_i64_load(&completed, KEEL_MEM_RELAXED) == 9,
            "reactor cancellation and close must wake the sleepers");
    keel_sl_sched_destroy(sched);
}

extern uint64_t kova_sl_inline_frame_hits(void);

static void test_ten_thousand_sleeping_tasks(void) {
    enum { task_count = 10000 };
    const keel_sl_stats_t before = keel_sl_global_stats();
    const uint64_t inline_before = kova_sl_inline_frame_hits();
    keel_atomic_i64_t completed = {0};
    keel_reactor_t* reactor = keel_reactor_create();
    keel_sl_sched_t* sched = keel_sl_sched_create_local(0);
    require(reactor && sched, "reactor or scheduler creation failed");
    const uint64_t prior_suspends = keel_sl_sched_stats(sched).suspends;
    for (int i = 0; i < task_count; ++i)
        spawn_sleep(sched, reactor, NULL, INT64_C(1000000000), KEEL_IO_OK, &completed);

    const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(10000000000);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1, "sleeping tasks did not drain");
    require(keel_atomic_i64_load(&completed, KEEL_MEM_RELAXED) == task_count, "not all stackless tasks woke and completed");
    const keel_sl_stats_t stats = keel_sl_sched_stats(sched);
    require(stats.spawned == task_count && stats.completed == task_count && stats.active == 0,
            "scheduler must account for all 10,000 sleepers");
    require(stats.suspends - prior_suspends == task_count, "each sleeper must arm exactly one timer");
    require(stats.stackful_fallbacks == before.stackful_fallbacks, "reactor sleeps must stay stackless");
    keel_sl_sched_destroy(sched);
    keel_reactor_destroy(reactor);

    const keel_sl_stats_t after = keel_sl_global_stats();
    const uint64_t inline_delta = kova_sl_inline_frame_hits() - inline_before;
    require(after.frame_bytes_live == before.frame_bytes_live, "task frame slab leak");
    require(after.frame_bytes_peak > before.frame_bytes_peak || inline_delta >= (uint64_t)task_count,
            "sleeping tasks must allocate real frames (arena or 192B inline slot)");
    require(after.frame_bytes_peak / task_count < 1024, "sleeping frames must stay under 1 KiB per task");
}

#if !defined(_WIN32)
static void pause_millisecond(void) {
    const struct timespec delay = {.tv_nsec = 1000000};
    nanosleep(&delay, NULL);
}

void keel_wait_op_reset(keel_wait_op_t* op);

typedef struct {
    keel_sl_sched_t* sched;
    keel_mpmc_chan_t* channel;
    keel_atomic_i64_t wake_blocked, release_wake, destroying, destroyed;
} channel_wake_race;

static void ignore_test_wake_ref(keel_wake_target_t* target) { (void)target; }

static void hold_channel_wake(keel_wake_target_t* target) {
    channel_wake_race* race = (void*)target;
    keel_atomic_i64_store(&race->wake_blocked, 1, KEEL_MEM_RELEASE);
    while (!keel_atomic_i64_load(&race->release_wake, KEEL_MEM_ACQUIRE)) pause_millisecond();
}

static void* close_wake_race_channel(void* arg) {
    channel_wake_race* race = arg;
    keel_mpmc_chan_close(race->channel);
    return NULL;
}

static void* destroy_wake_race_scheduler(void* arg) {
    channel_wake_race* race = arg;
    keel_atomic_i64_store(&race->destroying, 1, KEEL_MEM_RELEASE);
    keel_sl_sched_destroy(race->sched);
    keel_atomic_i64_store(&race->destroyed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

typedef struct {
    int64_t manager;
    keel_sl_sched_t* direct;
    pthread_t owner;
    int callbacks;
} local_owner_probe;

static void* local_owner_entry(void* arg) {
    local_owner_probe* probe = arg;
    require(pthread_equal(pthread_self(), probe->owner), "local callback escaped to foreign thread");
    const int64_t end = (int64_t)keel_monotonic_now_ns() + 10000000;
    if (probe->direct) {
        require(!keel_sl_sched_wait_idle(probe->direct, end), "reentrant local scheduler drive");
    } else {
        require(!keel_vthread_join(probe->manager, end), "reentrant local manager drive");
        require(keel_vthread_pump(probe->manager, 1) == -1, "reentrant local pump");
    }
    ++probe->callbacks;
    return NULL;
}

static void* foreign_local_join(void* arg) {
    local_owner_probe* probe = arg;
    const int64_t end = (int64_t)keel_monotonic_now_ns() + 100000000;
    if (probe->direct) {
        require(!keel_sl_sched_wait_idle(probe->direct, end), "foreign thread drove local scheduler");
    } else {
        /* Lazy scheduler allocation must retain the creator as owner. */
        require(keel_vthread_spawn_stackless(probe->manager, local_owner_entry, probe) ==
                    KEEL_SPAWN_OK, "foreign submission to local manager failed");
        require(!keel_vthread_join(probe->manager, end), "foreign thread drove local manager");
        require(keel_vthread_pump(probe->manager, 1) == -1, "foreign pump");
    }
    return NULL;
}

static void await_other_lane(void* arg) {
    bool* ready = arg;
    while (!*ready) keel_coro_yield();
}

static void* release_other_lane(void* arg) {
    *(bool*)arg = true;
    return NULL;
}

static void test_local_mixed_join(void) {
    bool ready = false;
    int64_t manager = keel_vthread_local_create(2);
    require(manager != 0, "mixed join manager setup");
    require(keel_vthread_spawn_native(manager, await_other_lane, &ready) == KEEL_SPAWN_OK,
            "mixed join waiter");
    require(keel_vthread_spawn_stackless(manager, release_other_lane, &ready) == KEEL_SPAWN_OK,
            "mixed join release");
    require(keel_vthread_join(manager, (int64_t)keel_monotonic_now_ns() + 250000000),
            "local join starved the second lane");
    require(ready, "second lane never ran");
    keel_vthread_destroy(manager);
}

static void test_local_mixed_pump(void) {
    local_owner_probe probe = {.owner = pthread_self(), .manager = keel_vthread_local_create(8)};
    require(probe.manager != 0, "mixed manager setup");
    int native = 0;
    for (int i = 0; i < 3; ++i) {
        require(keel_vthread_spawn_native(probe.manager, native_manager_task, &native) ==
                    KEEL_SPAWN_OK, "mixed native spawn");
        require(keel_vthread_spawn_stackless(probe.manager, local_owner_entry, &probe) ==
                    KEEL_SPAWN_OK, "mixed stackless spawn");
    }
    for (int i = 1; i <= 6; ++i) {
        require(keel_vthread_pump(probe.manager, 1) == 1, "single step must progress");
        require(native + probe.callbacks == i, "single step dispatched multiple tasks");
        require((i & 1) || native == probe.callbacks, "pump starved a ready lane");
    }
    scheduler_sleep timer = {scheduler_sleep_resume, scheduler_sleep_destroy, 1, KEEL_IO_OK, 0, false};
    require(keel_vthread_spawn_stackless(probe.manager, coro_entry, &timer) == KEEL_SPAWN_OK,
            "pump timer spawn");
    require(keel_vthread_pump(probe.manager, 1) == 1 && timer.resumes == 1, "pump timer arm");
    pause_millisecond();
    require(keel_vthread_pump(probe.manager, 1) == 1 && timer.resumes == 1, "unbudgeted timer resume");
    require(keel_vthread_pump(probe.manager, 1) == 1 && timer.resumes == 2, "timer not resumed");
    require(keel_vthread_pump(probe.manager, 1) == 0, "idle manager made progress");
    keel_vthread_destroy(probe.manager);
}

static void test_local_stackless_owner(void) {
    for (int direct = 0; direct < 2; ++direct) {
        local_owner_probe probe = {0};
        probe.owner = pthread_self();
        if (direct) {
            probe.direct = keel_sl_sched_create_local(1);
            require(probe.direct && keel_sl_sched_spawn(probe.direct, local_owner_entry, &probe) ==
                        KEEL_SPAWN_OK, "local scheduler setup");
        } else {
            probe.manager = keel_vthread_local_create(1);
            require(probe.manager != 0, "local manager setup");
        }
        pthread_t worker;
        require(!pthread_create(&worker, NULL, foreign_local_join, &probe), "foreign worker start");
        require(!pthread_join(worker, NULL), "foreign worker join");
        require(probe.callbacks == 0, "worker executed local task");
        if (direct) {
            require(!keel_sl_sched_wait_idle(probe.direct, 1), "expired budget dispatched ready task");
            require(keel_sl_sched_wait_idle(probe.direct, 0), "owner failed to drain local scheduler");
            keel_sl_sched_destroy(probe.direct);
        } else {
            require(!keel_vthread_join(probe.manager, 1), "expired manager budget dispatched ready task");
            require(keel_vthread_join(probe.manager, 0), "owner failed to drain local manager");
            keel_vthread_destroy(probe.manager);
        }
        require(probe.callbacks == 1, "owner did not execute task exactly once");
    }
}

static void test_scheduler_destroy_waits_for_claimed_channel_wake(void) {
    channel_wake_race race = {0};
    race.channel = keel_mpmc_chan_create(0);
    race.sched = keel_sl_sched_create(1, 0);
    require(race.channel && race.sched, "channel wake race setup failed");

    /* Close claims and retires both receivers before delivering their wakes.
     * The first receiver holds delivery of the stackless receiver's wake. */
    static const keel_wake_ops_t ops = {
        ignore_test_wake_ref, ignore_test_wake_ref, hold_channel_wake};
    keel_wait_op_t op = {0};
    keel_wait_op_reset(&op);
    op.waker = (keel_carrier_waker_t){(keel_wake_target_t*)&race, &ops};
    keel_carrier_wait_node_t node = {0};
    keel_wait_status_t status = 0;
    int64_t received = 0;
    require(!keel_mpmc_chan_wait_op_arm_recv(race.channel, &op, &node, &received, &status),
            "wake barrier receiver must register");

    int cleaned = 0;
    channel_parked_coro* task = malloc(sizeof(*task));
    require(task != NULL, "channel wake race task allocation failed");
    *task = (channel_parked_coro){
        channel_parked_coro_resume, channel_parked_coro_destroy, race.channel, 0, &cleaned};
    const int64_t suspends = keel_sl_global_stats().suspends;
    require(keel_sl_sched_spawn(race.sched, coro_entry, task) == KEEL_SPAWN_OK, "wake race spawn");
    const uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (keel_sl_global_stats().suspends == suspends && keel_monotonic_now_ns() < deadline)
        pause_millisecond();
    require(keel_sl_global_stats().suspends > suspends, "stackless receiver did not register");

    pthread_t closer, destroyer;
    require(pthread_create(&closer, NULL, close_wake_race_channel, &race) == 0, "start channel close");
    while (!keel_atomic_i64_load(&race.wake_blocked, KEEL_MEM_ACQUIRE) && keel_monotonic_now_ns() < deadline)
        pause_millisecond();
    require(keel_atomic_i64_load(&race.wake_blocked, KEEL_MEM_ACQUIRE), "channel close did not claim the batch");
    require(pthread_create(&destroyer, NULL, destroy_wake_race_scheduler, &race) == 0, "start scheduler destroy");
    while (!keel_atomic_i64_load(&race.destroying, KEEL_MEM_ACQUIRE) && keel_monotonic_now_ns() < deadline)
        pause_millisecond();
    require(keel_atomic_i64_load(&race.destroying, KEEL_MEM_ACQUIRE), "scheduler destroy did not start");
    for (int i = 0; i < 20; ++i) pause_millisecond();
    require(!keel_atomic_i64_load(&race.destroyed, KEEL_MEM_ACQUIRE),
            "scheduler destroy must wait for the claimed channel wake");
    keel_atomic_i64_store(&race.release_wake, 1, KEEL_MEM_RELEASE);
    require(pthread_join(closer, NULL) == 0, "join channel close");
    require(pthread_join(destroyer, NULL) == 0, "join scheduler destroy");
    require(cleaned == 1, "claimed wake teardown must destroy the coroutine once");
    keel_mpmc_chan_destroy(race.channel);
}

typedef struct {
    keel_mpmc_chan_t* channel1;
    keel_mpmc_chan_t* channel2;
    int64_t r1_timeout_ns;
    int64_t r2_timeout_ns;
    int64_t recv1;
    int64_t recv2;
    int32_t status1;
    int32_t status2;
    keel_atomic_i64_t start_close;
    keel_atomic_i64_t entering_round2;
    keel_atomic_i64_t round2_armed;
    keel_atomic_i64_t completed;
    keel_atomic_i64_t destroyed;
} consecutive_await_arg_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    consecutive_await_arg_t* arg;
} consecutive_await_frame_t;

static void* close_consecutive_await_channel(void* raw) {
    consecutive_await_arg_t* arg = raw;
    while (!keel_atomic_i64_load(&arg->start_close, KEEL_MEM_ACQUIRE)) sched_yield();
    keel_mpmc_chan_close(arg->channel1);
    return NULL;
}

static int32_t consecutive_await_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    consecutive_await_frame_t* f = (consecutive_await_frame_t*)h;
    consecutive_await_arg_t* arg = f->arg;
    if (h->state == 0) {
        h->state = 1;
        const int64_t r1_deadline = (int64_t)keel_monotonic_now_ns() + arg->r1_timeout_ns;
        if (keel_sl_mpmc_chan_recv_wait_init(ctx, arg->channel1, &arg->recv1, NULL,
                                             r1_deadline, &arg->status1) != NULL) {
            return KEEL_POLL_TAILCALL;
        }
    }
    if (h->state == 1) {
        h->state = 2;
        keel_atomic_i64_store(&arg->entering_round2, 1, KEEL_MEM_RELEASE);
        const int64_t r2_deadline = (int64_t)keel_monotonic_now_ns() + arg->r2_timeout_ns;
        keel_coro_frame_hdr_t* child = keel_sl_mpmc_chan_recv_wait_init(
            ctx, arg->channel2, &arg->recv2, NULL, r2_deadline, &arg->status2);
        keel_atomic_i64_store(&arg->round2_armed, 1, KEEL_MEM_RELEASE);
        if (child != NULL) {
            return KEEL_POLL_TAILCALL;
        }
    }
    keel_atomic_i64_store(&arg->completed, 1, KEEL_MEM_RELEASE);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t consecutive_await_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    consecutive_await_frame_t* f = (consecutive_await_frame_t*)h;
    keel_atomic_i64_fetch_add(&f->arg->destroyed, 1, KEEL_MEM_RELEASE);
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* consecutive_await_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    consecutive_await_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "consecutive await frame allocation failed");
    memset(f, 0, sizeof(*f));
    f->arg = (consecutive_await_arg_t*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, consecutive_await_resume, consecutive_await_destroy,
                         "consecutive_await", sizeof(*f), flags);
    return &f->hdr;
}

static void test_consecutive_await_drains_claimed_wake(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    for (int iter = 0; iter < 4; ++iter) {
        channel_wake_race barrier = {0};
        keel_mpmc_chan_t* ch1 = keel_mpmc_chan_create(0);
        keel_mpmc_chan_t* ch2 = keel_mpmc_chan_create(1);
        keel_sl_sched_t* sched = keel_sl_sched_create(1, 0);
        require(ch1 && ch2 && sched, "consecutive await setup failed");

        /* Register a barrier receiver first so closing ch1 settles both
         * receivers and retains the stackless task's wake, then stalls before
         * delivering and releasing that wake. */
        static const keel_wake_ops_t ops = {
            ignore_test_wake_ref, ignore_test_wake_ref, hold_channel_wake};
        keel_wait_op_t op = {0};
        keel_wait_op_reset(&op);
        op.waker = (keel_carrier_waker_t){(keel_wake_target_t*)&barrier, &ops};
        keel_carrier_wait_node_t node = {0};
        keel_wait_status_t barrier_status = 0;
        int64_t barrier_received = 0;
        require(!keel_mpmc_chan_wait_op_arm_recv(ch1, &op, &node, &barrier_received, &barrier_status),
                "consecutive await barrier receiver must register");

        consecutive_await_arg_t arg = {
            .channel1 = ch1,
            .channel2 = ch2,
            .r1_timeout_ns = INT64_C(80000000),
            .r2_timeout_ns = INT64_C(5000000000),
        };
        pthread_t closer;
        require(pthread_create(&closer, NULL, close_consecutive_await_channel, &arg) == 0,
                "start consecutive await closer");

        const int64_t suspends = keel_sl_global_stats().suspends;
        require(keel_sl_sched_spawn_frame(sched, consecutive_await_init, &arg, NULL) == KEEL_SPAWN_OK,
                "consecutive await task spawn failed");

        const uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
        while (keel_sl_global_stats().suspends == suspends && keel_monotonic_now_ns() < deadline)
            sched_yield();
        require(keel_sl_global_stats().suspends > suspends, "round 1 await did not park");

        /* Close ch1 immediately so round 1 settles as CLOSED with an in-flight wake. */
        keel_atomic_i64_store(&arg.start_close, 1, KEEL_MEM_RELEASE);
        while (!keel_atomic_i64_load(&barrier.wake_blocked, KEEL_MEM_ACQUIRE) &&
               keel_monotonic_now_ns() < deadline)
            pause_millisecond();
        require(keel_atomic_i64_load(&barrier.wake_blocked, KEEL_MEM_ACQUIRE),
                "round 1 close did not claim wake batch");

        /* Round 1's short timer resumes the task while round 1's wake is still
         * claimed; round 2 must drain that wake before resetting wait_op. */
        while (!keel_atomic_i64_load(&arg.entering_round2, KEEL_MEM_ACQUIRE) &&
               keel_monotonic_now_ns() < deadline)
            pause_millisecond();
        require(keel_atomic_i64_load(&arg.entering_round2, KEEL_MEM_ACQUIRE),
                "task did not advance to round 2 await");
        for (int i = 0; i < 20; ++i) pause_millisecond();
        require(!keel_atomic_i64_load(&arg.round2_armed, KEEL_MEM_ACQUIRE),
                "round 2 await must drain claimed round 1 wake before rearming");

        keel_atomic_i64_store(&barrier.release_wake, 1, KEEL_MEM_RELEASE);
        require(pthread_join(closer, NULL) == 0, "join consecutive await closer");

        while (!keel_atomic_i64_load(&arg.round2_armed, KEEL_MEM_ACQUIRE) &&
               keel_monotonic_now_ns() < deadline)
            pause_millisecond();
        require(keel_atomic_i64_load(&arg.round2_armed, KEEL_MEM_ACQUIRE),
                "round 2 await did not arm after round 1 wake drained");

        for (int i = 0; i < 20; ++i) pause_millisecond();
        require(!keel_atomic_i64_load(&arg.completed, KEEL_MEM_ACQUIRE),
                "stale round 1 wake must not complete round 2 await");

        const int64_t expected = 40 + iter;
        keel_wait_status_t send_status = KEEL_SYNC_WAIT_CLOSED;
        require(keel_mpmc_chan_try_send_status(ch2, expected, &send_status) &&
                    send_status == KEEL_WAIT_OK,
                "round 2 channel send failed");

        require(keel_sl_sched_wait_idle(sched, (int64_t)deadline) == 1,
                "consecutive await task did not drain");
        require(keel_atomic_i64_load(&arg.completed, KEEL_MEM_ACQUIRE) == 1,
                "consecutive await task must complete once");
        require(keel_atomic_i64_load(&arg.destroyed, KEEL_MEM_ACQUIRE) == 1,
                "consecutive await frame must be destroyed once");
        require(arg.status1 == KEEL_SYNC_WAIT_CLOSED,
                "round 1 must observe CLOSED settlement (got %d)", arg.status1);
        require(arg.status2 == KEEL_WAIT_OK && arg.recv2 == expected,
                "round 2 must receive payload cleanly (status=%d, recv=%" PRId64 ")",
                arg.status2, arg.recv2);

        keel_sl_sched_destroy(sched);
        keel_mpmc_chan_destroy(ch2);
        keel_mpmc_chan_destroy(ch1);
    }

    /* Verify sync block_on (sync_wait != NULL, sched_task_view == NULL) is not
     * treated as a scheduler wake target during consecutive awaits. */
    keel_mpmc_chan_t* sync_ch1 = keel_mpmc_chan_create(0);
    keel_mpmc_chan_t* sync_ch2 = keel_mpmc_chan_create(0);
    require(sync_ch1 && sync_ch2, "sync consecutive await setup failed");
    consecutive_await_arg_t sync_arg = {
        .channel1 = sync_ch1,
        .channel2 = sync_ch2,
        .r1_timeout_ns = INT64_C(5000000),
        .r2_timeout_ns = INT64_C(5000000),
    };
    require(keel_sl_block_on_init(consecutive_await_init, &sync_arg, NULL) == 0,
            "sync block_on consecutive await failed");
    require(keel_atomic_i64_load(&sync_arg.completed, KEEL_MEM_ACQUIRE) == 1 &&
                keel_atomic_i64_load(&sync_arg.destroyed, KEEL_MEM_ACQUIRE) == 1,
            "sync block_on consecutive await must complete and destroy once");
    require(sync_arg.status1 == KEEL_SYNC_WAIT_TIMED_OUT && sync_arg.status2 == KEEL_SYNC_WAIT_TIMED_OUT,
            "sync block_on consecutive await must preserve timeout outcomes (got %d, %d)",
            sync_arg.status1, sync_arg.status2);
    keel_mpmc_chan_destroy(sync_ch2);
    keel_mpmc_chan_destroy(sync_ch1);

    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "consecutive await leaked active task");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "consecutive await leaked frame slab");
}

typedef struct {
    int64_t manager;
    keel_atomic_i64_t start;
    int64_t spawn_status;
    keel_atomic_i64_t completed;
    bool use_frame;
} manager_spawn_race;

static void* complete_manager_stackless_task(void* arg) {
    manager_spawn_race* race = arg;
    keel_atomic_i64_fetch_add(&race->completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static keel_coro_frame_hdr_t* complete_manager_stackless_frame(
    keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)ctx;
    (void)out;
    manager_spawn_race* race = arg;
    keel_atomic_i64_fetch_add(&race->completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static void spawn_first_manager_stackless_task(void* arg) {
    manager_spawn_race* race = arg;
    while (!keel_atomic_i64_load(&race->start, KEEL_MEM_ACQUIRE)) sched_yield();
    if (race->use_frame) {
        race->spawn_status = (int64_t)keel_vthread_spawn_stackless_frame(
            race->manager, complete_manager_stackless_frame, race, NULL);
    } else {
        race->spawn_status = keel_vthread_spawn_stackless(
            race->manager, complete_manager_stackless_task, race);
    }
}

static void test_manager_destroy_races_first_stackless_spawn(void) {
    const int64_t active = keel_sl_global_stats().active;
    for (int mode = 0; mode < 2; ++mode) {
        for (int i = 0; i < 64; ++i) {
            manager_spawn_race race = {
                .manager = keel_vthread_isolated_create(1, 0),
                .spawn_status = -1,
                .use_frame = (mode == 1),
            };
            require(race.manager != 0, "spawn race manager creation failed");
            /* This managed task keeps the manager alive until the spawn returns. */
            require(keel_vthread_spawn_native(race.manager, spawn_first_manager_stackless_task, &race)
                        == KEEL_SPAWN_OK, "spawn race native task");
            keel_atomic_i64_store(&race.start, 1, KEEL_MEM_RELEASE);
            keel_vthread_destroy(race.manager);
            const int64_t completed = keel_atomic_i64_load(&race.completed, KEEL_MEM_ACQUIRE);
            require((race.spawn_status == KEEL_SPAWN_OK && completed == 1) ||
                    (race.spawn_status == KEEL_SPAWN_SHUTTING_DOWN && completed == 0),
                    "first stackless %s spawn must drain or reject at shutdown (status=%" PRId64 ", completed=%" PRId64 ")",
                    race.use_frame ? "frame" : "entry", race.spawn_status, completed);
        }
    }
    require(keel_sl_global_stats().active == active, "first stackless spawn leaked an active task");
}

typedef struct {
    keel_atomic_i64_t* shared_completed;
    keel_atomic_i64_t slot_hits;
} manager_slot_task;

static void* manager_slot_entry(void* arg) {
    manager_slot_task* slot = arg;
    keel_atomic_i64_fetch_add(&slot->slot_hits, 1, KEEL_MEM_RELAXED);
    keel_atomic_i64_fetch_add(slot->shared_completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static keel_coro_frame_hdr_t* manager_slot_frame_init(
    keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)ctx;
    (void)out;
    manager_slot_task* slot = arg;
    keel_atomic_i64_fetch_add(&slot->slot_hits, 1, KEEL_MEM_RELAXED);
    keel_atomic_i64_fetch_add(slot->shared_completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

enum {
    FIRST_SPAWN_THREADS = 4,
    FIRST_SPAWN_PER_THREAD = 32,
};

typedef struct {
    int64_t manager;
    keel_atomic_i64_t* ready;
    keel_atomic_i64_t* go;
    keel_atomic_i64_t* completed;
    manager_slot_task* slots;
    bool use_frame;
} first_spawn_worker_ctx;

static void* first_spawn_worker(void* arg) {
    first_spawn_worker_ctx* ctx = arg;
    keel_atomic_i64_fetch_add(ctx->ready, 1, KEEL_MEM_RELEASE);
    while (!keel_atomic_i64_load(ctx->go, KEEL_MEM_ACQUIRE)) sched_yield();
    for (int i = 0; i < FIRST_SPAWN_PER_THREAD; ++i) {
        ctx->slots[i].shared_completed = ctx->completed;
        int64_t status = ctx->use_frame
            ? (int64_t)keel_vthread_spawn_stackless_frame(
                  ctx->manager, manager_slot_frame_init, &ctx->slots[i], NULL)
            : keel_vthread_spawn_stackless(
                  ctx->manager, manager_slot_entry, &ctx->slots[i]);
        require(status == KEEL_SPAWN_OK,
                "concurrent first stackless spawn failed (status=%" PRId64 ")", status);
    }
    return NULL;
}

static void test_manager_concurrent_first_stackless_spawn(void) {
    const int64_t active = keel_sl_global_stats().active;
    const int total = FIRST_SPAWN_THREADS * FIRST_SPAWN_PER_THREAD;
    for (int round = 0; round < 16; ++round) {
        int64_t manager = keel_vthread_isolated_create(2, 0);
        require(manager != 0, "concurrent first spawn manager creation failed");
        keel_atomic_i64_t ready = {0};
        keel_atomic_i64_t go = {0};
        keel_atomic_i64_t completed = {0};
        manager_slot_task slots[FIRST_SPAWN_THREADS * FIRST_SPAWN_PER_THREAD];
        memset(slots, 0, sizeof(slots));
        first_spawn_worker_ctx workers[FIRST_SPAWN_THREADS];
        pthread_t threads[FIRST_SPAWN_THREADS];
        for (int t = 0; t < FIRST_SPAWN_THREADS; ++t) {
            workers[t] = (first_spawn_worker_ctx){
                .manager = manager,
                .ready = &ready,
                .go = &go,
                .completed = &completed,
                .slots = &slots[t * FIRST_SPAWN_PER_THREAD],
                .use_frame = ((t + round) & 1) != 0,
            };
            require(pthread_create(&threads[t], NULL, first_spawn_worker, &workers[t]) == 0,
                    "start concurrent first spawn thread");
        }
        while (keel_atomic_i64_load(&ready, KEEL_MEM_ACQUIRE) < FIRST_SPAWN_THREADS) sched_yield();
        keel_atomic_i64_store(&go, 1, KEEL_MEM_RELEASE);
        for (int t = 0; t < FIRST_SPAWN_THREADS; ++t) {
            require(pthread_join(threads[t], NULL) == 0, "join concurrent first spawn thread");
        }
        require(keel_vthread_join(manager, 0) == 1, "concurrent first spawn join failed");
        require(keel_atomic_i64_load(&completed, KEEL_MEM_ACQUIRE) == total,
                "concurrent first spawn completed mismatch (got %" PRId64 ", expected %d)",
                keel_atomic_i64_load(&completed, KEEL_MEM_ACQUIRE), total);
        for (int i = 0; i < total; ++i) {
            require(keel_atomic_i64_load(&slots[i].slot_hits, KEEL_MEM_ACQUIRE) == 1,
                    "task %d must execute exactly once", i);
        }
        require(keel_vthread_spawned(manager) == total &&
                keel_vthread_completed(manager) == total &&
                keel_vthread_active(manager) == 0,
                "single scheduler publication accounting mismatch");
        require(keel_vthread_destroy_checked(manager) == 0, "concurrent first spawn destroy failed");
    }
    require(keel_sl_global_stats().active == active,
            "concurrent first stackless spawn leaked active tasks");
}

typedef struct {
    int64_t manager;
    keel_atomic_i64_t ready;
    keel_atomic_i64_t go;
    keel_atomic_i64_t submitted;
    keel_atomic_i64_t completed;
} shutdown_race_ctx;

typedef struct {
    shutdown_race_ctx* shared;
    bool use_frame;
} shutdown_race_submitter_arg;

static void* shutdown_race_entry(void* arg) {
    shutdown_race_ctx* ctx = arg;
    keel_atomic_i64_fetch_add(&ctx->completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static keel_coro_frame_hdr_t* shutdown_race_frame_init(
    keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)ctx;
    (void)out;
    shutdown_race_ctx* shared = arg;
    keel_atomic_i64_fetch_add(&shared->completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static void* shutdown_race_submitter(void* arg) {
    shutdown_race_submitter_arg* sub = arg;
    shutdown_race_ctx* ctx = sub->shared;
    keel_atomic_i64_fetch_add(&ctx->ready, 1, KEEL_MEM_RELEASE);
    while (!keel_atomic_i64_load(&ctx->go, KEEL_MEM_ACQUIRE)) sched_yield();
    for (int i = 0; i < 64; ++i) {
        int64_t status = sub->use_frame
            ? (int64_t)keel_vthread_spawn_stackless_frame(
                  ctx->manager, shutdown_race_frame_init, ctx, NULL)
            : keel_vthread_spawn_stackless(
                  ctx->manager, shutdown_race_entry, ctx);
        if (status == KEEL_SPAWN_OK) {
            keel_atomic_i64_fetch_add(&ctx->submitted, 1, KEEL_MEM_RELEASE);
        } else {
            require(status == KEEL_SPAWN_SHUTTING_DOWN,
                    "shutdown race must reject with SHUTTING_DOWN (got %" PRId64 ")", status);
            break;
        }
        if ((i & 3) == 3) sched_yield();
    }
    return NULL;
}

static void test_manager_stackless_spawn_races_close_join_cleanup_destroy(void) {
    const int64_t active = keel_sl_global_stats().active;
    for (int round = 0; round < 30; ++round) {
        const int mode = round % 3;
        shutdown_race_ctx ctx = {.manager = keel_vthread_isolated_create(2, 0)};
        require(ctx.manager != 0, "shutdown race manager creation failed");
        shutdown_race_submitter_arg args[3] = {
            {.shared = &ctx, .use_frame = false},
            {.shared = &ctx, .use_frame = true},
            {.shared = &ctx, .use_frame = ((round & 1) != 0)},
        };
        pthread_t threads[3];
        for (int t = 0; t < 3; ++t) {
            require(pthread_create(&threads[t], NULL, shutdown_race_submitter, &args[t]) == 0,
                    "start shutdown race submitter");
        }
        while (keel_atomic_i64_load(&ctx.ready, KEEL_MEM_ACQUIRE) < 3) sched_yield();
        keel_atomic_i64_store(&ctx.go, 1, KEEL_MEM_RELEASE);
        for (int y = 0; y < (round & 3); ++y) sched_yield();

        if (mode == 0) {
            keel_vthread_close(ctx.manager);
            require(keel_vthread_join_cleanup(ctx.manager, 0) == 0, "close + join_cleanup failed");
            const int64_t at_drain = keel_atomic_i64_load(&ctx.completed, KEEL_MEM_ACQUIRE);
            require(keel_vthread_active(ctx.manager) == 0, "active nonzero after join_cleanup");
            for (int t = 0; t < 3; ++t) require(pthread_join(threads[t], NULL) == 0, "join race submitter");
            require(keel_atomic_i64_load(&ctx.completed, KEEL_MEM_ACQUIRE) == at_drain &&
                    at_drain == keel_atomic_i64_load(&ctx.submitted, KEEL_MEM_ACQUIRE),
                    "late task published after close + join_cleanup drain");
            require(keel_vthread_destroy_checked(ctx.manager) == 0, "destroy after close + join_cleanup");
        } else if (mode == 1) {
            require(keel_vthread_join_cleanup(ctx.manager, 0) == 0, "direct join_cleanup failed");
            const int64_t at_drain = keel_atomic_i64_load(&ctx.completed, KEEL_MEM_ACQUIRE);
            require(keel_vthread_active(ctx.manager) == 0, "active nonzero after direct join_cleanup");
            for (int t = 0; t < 3; ++t) require(pthread_join(threads[t], NULL) == 0, "join race submitter");
            require(keel_atomic_i64_load(&ctx.completed, KEEL_MEM_ACQUIRE) == at_drain &&
                    at_drain == keel_atomic_i64_load(&ctx.submitted, KEEL_MEM_ACQUIRE),
                    "late task published after direct join_cleanup drain");
            require(keel_vthread_destroy_checked(ctx.manager) == 0, "destroy after direct join_cleanup");
        } else {
            keel_vthread_close(ctx.manager);
            require(keel_vthread_destroy_checked(ctx.manager) == 0, "close + destroy failed");
            for (int t = 0; t < 3; ++t) require(pthread_join(threads[t], NULL) == 0, "join race submitter");
            require(keel_atomic_i64_load(&ctx.completed, KEEL_MEM_ACQUIRE) ==
                    keel_atomic_i64_load(&ctx.submitted, KEEL_MEM_ACQUIRE),
                    "admitted task missed by destroy drain");
        }
    }
    require(keel_sl_global_stats().active == active,
            "shutdown race leaked active tasks");
}

enum {
    INDEP_MANAGERS = 4,
    INDEP_TASKS_PER_MANAGER = 128,
};

typedef struct {
    int64_t manager;
    keel_atomic_i64_t* ready;
    keel_atomic_i64_t* go;
    keel_atomic_i64_t completed;
} independent_mgr_ctx;

static void* independent_mgr_entry(void* arg) {
    independent_mgr_ctx* ctx = arg;
    keel_atomic_i64_fetch_add(&ctx->completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static keel_coro_frame_hdr_t* independent_mgr_frame_init(
    keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)ctx;
    (void)out;
    independent_mgr_ctx* m = arg;
    keel_atomic_i64_fetch_add(&m->completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static void* independent_mgr_worker(void* arg) {
    independent_mgr_ctx* ctx = arg;
    keel_atomic_i64_fetch_add(ctx->ready, 1, KEEL_MEM_RELEASE);
    while (!keel_atomic_i64_load(ctx->go, KEEL_MEM_ACQUIRE)) sched_yield();
    for (int i = 0; i < INDEP_TASKS_PER_MANAGER; ++i) {
        int64_t status = (i & 1)
            ? (int64_t)keel_vthread_spawn_stackless_frame(
                  ctx->manager, independent_mgr_frame_init, ctx, NULL)
            : keel_vthread_spawn_stackless(
                  ctx->manager, independent_mgr_entry, ctx);
        require(status == KEEL_SPAWN_OK,
                "independent manager spawn failed (status=%" PRId64 ")", status);
    }
    require(keel_vthread_join_cleanup(ctx->manager, 0) == 0, "independent manager join_cleanup");
    require(keel_atomic_i64_load(&ctx->completed, KEEL_MEM_ACQUIRE) == INDEP_TASKS_PER_MANAGER,
            "independent manager completion count mismatch");
    require(keel_vthread_destroy_checked(ctx->manager) == 0, "independent manager destroy");
    return NULL;
}

static void test_manager_independent_concurrent_init_and_spawn(void) {
    const int64_t active = keel_sl_global_stats().active;
    keel_atomic_i64_t ready = {0};
    keel_atomic_i64_t go = {0};
    independent_mgr_ctx managers[INDEP_MANAGERS];
    pthread_t threads[INDEP_MANAGERS];
    for (int i = 0; i < INDEP_MANAGERS; ++i) {
        managers[i] = (independent_mgr_ctx){
            .manager = keel_vthread_isolated_create(1, 0),
            .ready = &ready,
            .go = &go,
        };
        require(managers[i].manager != 0, "independent manager create failed");
        require(pthread_create(&threads[i], NULL, independent_mgr_worker, &managers[i]) == 0,
                "start independent manager worker");
    }
    while (keel_atomic_i64_load(&ready, KEEL_MEM_ACQUIRE) < INDEP_MANAGERS) sched_yield();
    keel_atomic_i64_store(&go, 1, KEEL_MEM_RELEASE);
    for (int i = 0; i < INDEP_MANAGERS; ++i) {
        require(pthread_join(threads[i], NULL) == 0, "join independent manager worker");
    }
    require(keel_sl_global_stats().active == active,
            "independent concurrent managers leaked active tasks");
}

typedef struct {
    int64_t manager;
    pthread_t owner;
    keel_atomic_i64_t owner_hits;
    keel_atomic_i64_t foreign_hits;
} local_foreign_ctx;

static void* local_foreign_entry(void* arg) {
    local_foreign_ctx* ctx = arg;
    if (pthread_equal(pthread_self(), ctx->owner)) {
        keel_atomic_i64_fetch_add(&ctx->owner_hits, 1, KEEL_MEM_RELEASE);
    } else {
        keel_atomic_i64_fetch_add(&ctx->foreign_hits, 1, KEEL_MEM_RELEASE);
    }
    return NULL;
}

static keel_coro_frame_hdr_t* local_foreign_frame_init(
    keel_task_ctx_t* task_ctx, void* arg, void* out) {
    (void)task_ctx;
    (void)out;
    local_foreign_ctx* ctx = arg;
    if (pthread_equal(pthread_self(), ctx->owner)) {
        keel_atomic_i64_fetch_add(&ctx->owner_hits, 1, KEEL_MEM_RELEASE);
    } else {
        keel_atomic_i64_fetch_add(&ctx->foreign_hits, 1, KEEL_MEM_RELEASE);
    }
    return NULL;
}

static void* local_foreign_submitter(void* arg) {
    local_foreign_ctx* ctx = arg;
    for (int i = 0; i < 8; ++i) {
        require(keel_vthread_spawn_stackless(ctx->manager, local_foreign_entry, ctx) == KEEL_SPAWN_OK,
                "foreign local stackless spawn failed");
        require(keel_vthread_spawn_stackless_frame(ctx->manager, local_foreign_frame_init, ctx, NULL) ==
                    KEEL_SPAWN_OK,
                "foreign local stackless frame spawn failed");
    }
    require(keel_vthread_join(ctx->manager, 0) == 0, "foreign local join must fail");
    require(keel_vthread_pump(ctx->manager, 1) == -1, "foreign local pump must fail");
    require(keel_vthread_join_cleanup(ctx->manager, 0) == -1, "foreign local join_cleanup must fail");
    require(keel_vthread_destroy_checked(ctx->manager) == -1, "foreign local destroy must fail");
    return NULL;
}

static void test_local_manager_foreign_stackless_spawn_and_owner_drain(void) {
    const int64_t active = keel_sl_global_stats().active;
    local_foreign_ctx ctx = {
        .manager = keel_vthread_local_create(0),
        .owner = pthread_self(),
    };
    require(ctx.manager != 0, "local foreign test manager creation failed");
    pthread_t t1, t2;
    require(pthread_create(&t1, NULL, local_foreign_submitter, &ctx) == 0 &&
            pthread_create(&t2, NULL, local_foreign_submitter, &ctx) == 0,
            "start foreign local submitters");
    require(pthread_join(t1, NULL) == 0 && pthread_join(t2, NULL) == 0,
            "join foreign local submitters");
    require(keel_atomic_i64_load(&ctx.owner_hits, KEEL_MEM_ACQUIRE) == 0 &&
            keel_atomic_i64_load(&ctx.foreign_hits, KEEL_MEM_ACQUIRE) == 0,
            "local tasks must not execute before owner drains");
    require(keel_vthread_join_cleanup(ctx.manager, 0) == 0, "owner join_cleanup failed");
    require(keel_atomic_i64_load(&ctx.owner_hits, KEEL_MEM_ACQUIRE) == 32 &&
            keel_atomic_i64_load(&ctx.foreign_hits, KEEL_MEM_ACQUIRE) == 0,
            "all 32 foreign-submitted local tasks must run on owner thread");
    require(keel_vthread_destroy_checked(ctx.manager) == 0, "owner local destroy failed");
    require(keel_sl_global_stats().active == active,
            "local foreign stackless spawn leaked active tasks");
}

static void* status_contract_entry(void* arg) {
    keel_atomic_i64_t* completed = arg;
    keel_atomic_i64_fetch_add(completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static keel_coro_frame_hdr_t* status_contract_frame_init(
    keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)ctx;
    (void)out;
    keel_atomic_i64_t* completed = arg;
    keel_atomic_i64_fetch_add(completed, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static void test_manager_stackless_admission_status_contracts(void) {
    const int64_t active = keel_sl_global_stats().active;
    int64_t manager = keel_vthread_local_create(2);
    require(manager != 0, "status contract manager creation failed");
    keel_atomic_i64_t completed = {0};

    /* Success up to capacity across both entry points. */
    require(keel_vthread_spawn_stackless(manager, status_contract_entry, &completed) == KEEL_SPAWN_OK,
            "first stackless entry spawn should succeed");
    require(keel_vthread_spawn_stackless_frame(manager, status_contract_frame_init, &completed, NULL) ==
                KEEL_SPAWN_OK,
            "second stackless frame spawn should succeed");

    /* Overloaded at capacity across both entry points. */
    require(keel_vthread_spawn_stackless(manager, status_contract_entry, &completed) ==
                KEEL_SPAWN_OVERLOADED,
            "entry spawn past capacity must return OVERLOADED");
    require(keel_vthread_spawn_stackless_frame(manager, status_contract_frame_init, &completed, NULL) ==
                KEEL_SPAWN_OVERLOADED,
            "frame spawn past capacity must return OVERLOADED");

    /* Invalid null entry/init_fn returns SHUTTING_DOWN. */
    require(keel_vthread_spawn_stackless(manager, NULL, &completed) == KEEL_SPAWN_SHUTTING_DOWN,
            "null entry must return SHUTTING_DOWN");
    require(keel_vthread_spawn_stackless_frame(manager, NULL, &completed, NULL) ==
                KEEL_SPAWN_SHUTTING_DOWN,
            "null init_fn must return SHUTTING_DOWN");

    /* After close, both entry points return SHUTTING_DOWN. */
    keel_vthread_close(manager);
    require(keel_vthread_spawn_stackless(manager, status_contract_entry, &completed) ==
                KEEL_SPAWN_SHUTTING_DOWN,
            "closed manager entry spawn must return SHUTTING_DOWN");
    require(keel_vthread_spawn_stackless_frame(manager, status_contract_frame_init, &completed, NULL) ==
                KEEL_SPAWN_SHUTTING_DOWN,
            "closed manager frame spawn must return SHUTTING_DOWN");

    /* Drain and verify both admitted tasks completed. */
    require(keel_vthread_join_cleanup(manager, 0) == 0, "status contract join_cleanup failed");
    require(keel_atomic_i64_load(&completed, KEEL_MEM_ACQUIRE) == 2,
            "both admitted tasks must complete during drain");
    require(keel_vthread_active(manager) == 0, "active count must be zero after drain");
    require(keel_vthread_destroy_checked(manager) == 0, "status contract destroy failed");

    /* After destroy, both entry points still return SHUTTING_DOWN. */
    require(keel_vthread_spawn_stackless(manager, status_contract_entry, &completed) ==
                KEEL_SPAWN_SHUTTING_DOWN,
            "destroyed manager entry spawn must return SHUTTING_DOWN");
    require(keel_vthread_spawn_stackless_frame(manager, status_contract_frame_init, &completed, NULL) ==
                KEEL_SPAWN_SHUTTING_DOWN,
            "destroyed manager frame spawn must return SHUTTING_DOWN");

    require(keel_sl_global_stats().active == active,
            "status contract test leaked active tasks");
}

static void* trigger_cancel(void* token) {
    keel_cancel_trigger(token);
    return NULL;
}

static void test_reactor_sleep_concurrent_cancel(void) {
    enum { task_count = 256 };
    keel_reactor_t* reactor = keel_reactor_create();
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
    require(reactor && sched, "reactor or scheduler creation failed");
    keel_cancel_state_t token;
    keel_cancel_init(&token, NULL, 0);
    keel_atomic_i64_t completed = {0};
    pthread_t canceler;
    for (int i = 0; i < task_count; ++i) {
        if (i == task_count / 2)
            require(pthread_create(&canceler, NULL, trigger_cancel, &token) == 0, "start canceler");
        spawn_sleep(sched, reactor, &token, INT64_C(5000000000), KEEL_IO_CANCELED, &completed);
    }
    require(pthread_join(canceler, NULL) == 0, "join canceler");
    const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(2000000000);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1 && keel_atomic_i64_load(&completed, KEEL_MEM_RELAXED) == task_count,
            "cancel racing with admission must wake all sleepers");
    keel_sl_sched_destroy(sched);
    keel_reactor_destroy(reactor);
}

typedef struct {
    keel_cancel_state_t token;
    keel_reactor_timer_t* timer;
    keel_atomic_i64_t registered, triggered, may_return, releasing, released;
} timer_callback;

static void cancel_from_timer(void* context, keel_io_err_t status) {
    timer_callback* cb = context;
    require(status == KEEL_IO_OK, "timer should expire normally");
    while (!keel_atomic_i64_load(&cb->registered, KEEL_MEM_ACQUIRE)) pause_millisecond();
    keel_cancel_trigger(&cb->token);
    keel_atomic_i64_store(&cb->triggered, 1, KEEL_MEM_RELEASE);
    while (!keel_atomic_i64_load(&cb->may_return, KEEL_MEM_ACQUIRE)) pause_millisecond();
}

static void* release_timer(void* context) {
    timer_callback* cb = context;
    keel_atomic_i64_store(&cb->releasing, 1, KEEL_MEM_RELEASE);
    keel_reactor_timer_release(cb->timer);
    keel_atomic_i64_store(&cb->released, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static void test_reactor_timer_callback_cancels_token(void) {
    timer_callback cb = {0};
    keel_cancel_init(&cb.token, NULL, 0);
    keel_reactor_t* reactor = keel_reactor_create();
    require(reactor != NULL, "reactor creation failed");
    require(keel_reactor_sleep_async(reactor, 1, &cb.token, cancel_from_timer, &cb, &cb.timer) ==
                KEEL_IO_OK && cb.timer, "callback timer registration failed");
    keel_atomic_i64_store(&cb.registered, 1, KEEL_MEM_RELEASE);
    const uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (!keel_atomic_i64_load(&cb.triggered, KEEL_MEM_ACQUIRE) && keel_monotonic_now_ns() < deadline) pause_millisecond();
    require(keel_atomic_i64_load(&cb.triggered, KEEL_MEM_ACQUIRE), "timer callback deadlocked while canceling its token");
    pthread_t releaser;
    require(pthread_create(&releaser, NULL, release_timer, &cb) == 0, "start timer release");
    while (!keel_atomic_i64_load(&cb.releasing, KEEL_MEM_ACQUIRE) && keel_monotonic_now_ns() < deadline) pause_millisecond();
    require(keel_atomic_i64_load(&cb.releasing, KEEL_MEM_ACQUIRE), "timer release did not start");
    for (int i = 0; i < 10; ++i) pause_millisecond();
    require(!keel_atomic_i64_load(&cb.released, KEEL_MEM_ACQUIRE), "timer release must wait for its callback");
    keel_atomic_i64_store(&cb.may_return, 1, KEEL_MEM_RELEASE);
    require(pthread_join(releaser, NULL) == 0 && keel_atomic_i64_load(&cb.released, KEEL_MEM_ACQUIRE), "complete timer release");
    keel_reactor_destroy(reactor);
}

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

    const size_t path_size = strlen(dir) + strlen(stem) + sizeof("/.kova");
    char* path = malloc(path_size);
    require(path != NULL, "temporary source path allocation failed");
    snprintf(path, path_size, "%s/%s.kova", dir, stem);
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

static bool compiler_supports_taskmgr(char* compiler) {
    const temp_source source = write_temp_source("taskmgr-probe",
        "package taskmgr_probe\n"
        "import std.task.{TaskMgr}\n"
        "fn main() -> i64 {\n"
        "    let mgr = TaskMgr.isolated(1, 1)\n"
        "    defer mgr.destroy()\n"
        "    return 0\n"
        "}\n");
    char* const args[] = {compiler, "check", source.path, NULL};
    process_result result = run_process(args);
    remove_temp_source(source);
    const bool supported = result.status == 0;
    const bool missing = !supported && strstr(result.err, "unresolved identifier `TaskMgr`") != NULL;
    require(supported || missing, "TaskMgr capability probe failed unexpectedly:\n%s%s",
            result.out, result.err);
    free_process_result(result);
    return supported;
}

static void require_stackless_stats(const process_result* result) {
    require(strstr(result->err, "stackless spawned=") != NULL,
            "stackless run must report statistics");
    require(strstr(result->err, "spawned=2 ") != NULL,
            "M23 unified stackless must lower both roots (including CoMutex) with zero stackful fallbacks");
    const char* susp_pos = strstr(result->err, "suspends=");
    require(susp_pos != NULL, "stackless run must report suspend count");
    const intmax_t suspends = strtoimax(susp_pos + strlen("suspends="), NULL, 10);
    require(suspends >= 4, "spilled child and nested awaits must record at least four suspensions");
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
        {"-O0", "--coro-mode=stackful", true},
        {"-O0", "--coro-mode=stackless", true},
        {"-O0", "--coro-mode=auto", true},
        {"-O2", "--coro-mode=stackful", true},
        {"-O2", "--coro-mode=stackless", true},
        {"-O2", "--coro-mode=auto", true},
        {"-O3", "--coro-mode=stackful", true},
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

/* A local alias of a named function can retain its Send proof. Pass an
 * erased parameter to isolate the Send check from suspension diagnostics. */
static void test_erased_capture_rejected(char* compiler) {
    const temp_source source = write_temp_source("capture-indirect",
        "package capture_indirect\n"
        "import std.task.{TaskMgr}\n"
        "pub fn launch(mgr: TaskMgr, callback: @no_suspend fn(i64) -> i64) {\n"
        "    assert(mgr.spawn(move || { assert_eq(callback(41), 42) }).is_ok())\n"
        "}\n"
        "fn main() {}\n");
    char* const args[] = {compiler, "check", source.path, NULL};
    process_result result = run_process(args);
    remove_temp_source(source);
    require(result.status == 1 && strstr(result.err, "E0945") && strstr(result.err, "Send"),
            "expected Send diagnostic for erased capture:\n%s%s", result.out, result.err);
    free_process_result(result);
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
            "import std.time.{Deadline}\n"
            "extern \"C\" fn keel_sl_stats_spawned() -> i64\n"
            "fn plus_one(value: i64) -> i64 { return value + 1 }\n"
            "fn main() -> i64 {\n"
            "    let mgr = TaskMgr.isolated(1, 4)\n"
            "    defer mgr.destroy()\n"
            "    let bias = 40\n"
            "    mgr.spawn(move || {\n"
            "        let callback: fn(i64) -> i64 = plus_one\n"
            "        let closure = move || { return bias + 1 }\n"
            "        assert_eq(callback(0) + closure(), 42)\n"
            "    }) catch { assert_eq(0, 1) }\n"
            "    assert_eq(if mgr.join(Deadline.none()) { 1 } else { 0 }, 1)\n"
            "    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)\n"
            "    eprintln(\"fallback indirect ok\")\n"
            "    return 0\n"
            "}\n",
        },
        {
            "fallback-scopes",
            "fallback scopes ok",
            "package fallback_scopes\n"
            "import std.mem.{ByteSize, ArenaMgr}\n"
            "import std.task.{Local, TaskMgr, SpawnErr}\n"
            "import std.time.{Deadline}\n"
            "extern \"C\" fn keel_sl_stats_spawned() -> i64\n"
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
            "        let arena = ArenaMgr.create(ByteSize.b(4096))\n"
            "        defer arena.destroy()\n"
            "        let mem_value = scoped(arena)\n"
            "        let request = Local[i64].create()\n"
            "        let request_value = request.with(5, || { return request.get_or(0) })\n"
            "        assert_eq(mem_value + request_value, 12)\n"
            "    }) catch { assert_eq(0, 1) }\n"
            "    assert_eq(if mgr.join(Deadline.none()) { 1 } else { 0 }, 1)\n"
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
            "import std.time.{Deadline}\n"
            "import std.err.{ErrorManager, ServiceErrMgr, TrapDecision, isolate}\n"
            "extern \"C\" fn keel_sl_stats_spawned() -> i64\n"
            "fn main() -> i64 {\n"
            "    let mgr = TaskMgr.isolated(1, 4)\n"
            "    defer mgr.destroy()\n"
            "    mgr.spawn(move || {\n"
            "        let err_mgr = ServiceErrMgr.create()\n"
            "        defer err_mgr.destroy()\n"
            "        let result = isolate(|| -> void { assert_msg(false, \"handled\") })\n"
            "        let Err(info) = result else { assert(false); return }\n"
            "        match err_mgr.decide(info, false) {\n"
            "            TrapDecision.IsolateTask => {},\n"
            "            _ => { assert(false) },\n"
            "        }\n"
            "        assert_eq(err_mgr.trap_count(), 1)\n"
            "        assert_eq(err_mgr.last_trap() == \"handled\", true)\n"
            "    }) catch { assert_eq(0, 1) }\n"
            "    assert_eq(if mgr.join(Deadline.none()) { 1 } else { 0 }, 1)\n"
            "    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)\n"
            "    eprintln(\"fallback err ok\")\n"
            "    return 0\n"
            "}\n",
        },
        {
            "fallback-blocking",
            "fallback blocking ok",
            "package fallback_blocking\n"
            "import std.task.{TaskMgr, TaskManager, SpawnErr}\n"
            "import std.time.{Deadline}\n"
            "import std.sync.{Mutex}\n"
            "extern \"C\" fn keel_sl_stats_spawned() -> i64\n"
            "fn keel_vthread_entry(entry: i64, value: i64) {\n"
            "    let mutex = Mutex[i64].create(value)\n"
            "    defer mutex.destroy()\n"
            "    mutex.with_lock(|n: i64| { assert_eq(n, 7) })\n"
            "}\n"
            "fn main() -> i64 {\n"
            "    let mgr = TaskMgr.isolated(1, 4)\n"
            "    defer mgr.destroy()\n"
            "    let mutex = Mutex[i64].create(7)\n"
            "    defer mutex.destroy()\n"
            "    mgr.spawn(move || {\n"
            "        mutex.with_lock(|value: i64| { assert_eq(value, 7) })\n"
            "    }) catch { assert_eq(0, 1) }\n"
            "    assert(mgr.join(Deadline.none()))\n"
            "    assert_eq(unsafe { keel_sl_stats_spawned() }, 0)\n"
            "    mgr.spawn_entry(0, 7) catch { assert_eq(0, 1) }\n"
            "    assert(mgr.join(Deadline.none()))\n"
            "    assert_eq(unsafe { keel_sl_stats_spawned() }, 1)\n"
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
        require(result.status == 0, "%s failed in auto mode:\n%s",
                cases[i].stem, result.err);
        require(strstr(result.err, cases[i].marker) != NULL,
                "%s did not run to completion", cases[i].stem);
        free_process_result(result);
    }
}

static const char* ir_definition(const char* ir, const char* symbol, size_t length) {
    const char* line = ir;
    while ((line = strstr(line, "define ")) != NULL) {
        const char* end = strchr(line, '\n');
        if (!end) break;
        const char* name = memchr(line, '@', (size_t)(end - line));
        if (name && (size_t)(end - name) > length && name[length] == '(' &&
            memcmp(name, symbol, length) == 0) return line;
        line = end + 1;
    }
    return NULL;
}

static void test_nested_child_cleanup_ir(char* compiler) {
    static const char source_text[] =
        "package nested_cleanup\n"
        "import std.io.{Reactor, IoErr}\n"
        "import std.task.{TaskMgr, SpawnErr}\n"
        "import std.time.{Deadline, Duration}\n"
        "fn child(reactor: Reactor, value: i64) -> i64 {\n"
        "    match reactor.sleep(Duration.from_secs(5)) {\n"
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
        "    }) catch { assert_eq(0, 1) }\n"
        "    assert_eq(if mgr.join(Deadline.none()) { 1 } else { 0 }, 1)\n"
        "    return 0\n"
        "}\n";
    const temp_source source = write_temp_source("nested-cleanup", source_text);
    char* const args[] = {compiler, "check", source.path, "--emit-llvm", "-O3",
                          "--coro-mode=stackless", NULL};
    const process_result result = run_process(args);
    remove_temp_source(source);
    require(result.status == 0, "nested cleanup IR emission failed:\n%s", result.err);

    static const char parent[] = "@\"kova_fn_nested_cleanup__parent$sl_destroy\"";
    const char* destroy = ir_definition(result.out, parent, sizeof(parent) - 1);
    require(destroy != NULL, "parent destruction function is missing");
    const char* end = strstr(destroy, "\n}");
    require(end != NULL, "nested child cleanup function is truncated");
    const char* free_call = strstr(destroy, "@keel_task_frame_free(");
    if (!free_call || free_call >= end) {
        // LLVM can fold identical destructors into a single shared body at -O3.
        const char* call = strstr(destroy, "tail call ");
        const char* target = call && call < end ? strchr(call, '@') : NULL;
        const char* args = target ? strchr(target, '(') : NULL;
        require(args && args < end, "parent destructor has no release or forwarding call");
        destroy = ir_definition(result.out, target, (size_t)(args - target));
        require(destroy != NULL, "shared destruction function is missing");
        end = strstr(destroy, "\n}");
        free_call = strstr(destroy, "@keel_task_frame_free(");
    }
    require(end && free_call && free_call < end,
            "destroying a suspended parent frame must release its M23 arena frame");
    free_process_result(result);
}
#endif


/* ============================================================
 * PR-01: Stackless scope cancellation & drain-safe destroy tests
 * ============================================================ */

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_atomic_i64_t* started;
    keel_atomic_i64_t* saw_canceled;
    keel_atomic_i64_t* sleep_status;
    keel_atomic_i64_t* exited;
    int64_t sleep_ns;
    int32_t out_status;
} scope_sleep_child_frame_t;

static int32_t scope_sleep_child_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    scope_sleep_child_frame_t* f = (scope_sleep_child_frame_t*)h;
    if (h->state == 0) {
        if (f->started) keel_atomic_i64_fetch_add(f->started, 1, KEEL_MEM_RELEASE);
        keel_coro_frame_hdr_t* child = keel_sl_sleep_init(ctx, f->sleep_ns, &f->out_status);
        if (child) {
            h->state = 1;
            return KEEL_POLL_TAILCALL;
        }
    }
    if (f->saw_canceled && keel_task_is_canceled()) {
        keel_atomic_i64_store(f->saw_canceled, 1, KEEL_MEM_RELEASE);
    }
    if (f->sleep_status) {
        keel_atomic_i64_store(f->sleep_status, f->out_status, KEEL_MEM_RELEASE);
    }
    if (f->exited) keel_atomic_i64_fetch_add(f->exited, 1, KEEL_MEM_RELEASE);
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t scope_sleep_child_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    scope_sleep_child_frame_t* f = (scope_sleep_child_frame_t*)h;
    if (f->exited && (h->flags & KEEL_CORO_HDR_COMPLETED) == 0) {
        keel_atomic_i64_fetch_add(f->exited, 1, KEEL_MEM_RELEASE);
    }
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    keel_atomic_i64_t* started;
    keel_atomic_i64_t* saw_canceled;
    keel_atomic_i64_t* sleep_status;
    keel_atomic_i64_t* exited;
    int64_t sleep_ns;
} scope_sleep_child_arg_t;

static keel_coro_frame_hdr_t* scope_sleep_child_init(keel_task_ctx_t* ctx, void* arg_ptr, void* out_ptr) {
    (void)out_ptr;
    scope_sleep_child_arg_t* arg = (scope_sleep_child_arg_t*)arg_ptr;
    uint32_t flags = 0;
    scope_sleep_child_frame_t* f = (scope_sleep_child_frame_t*)keel_task_frame_alloc(
        ctx, sizeof(*f), &flags);
    require(f != NULL, "scope_sleep_child_frame_t alloc failed");
    memset(f, 0, sizeof(*f));
    f->started = arg->started;
    f->saw_canceled = arg->saw_canceled;
    f->sleep_status = arg->sleep_status;
    f->exited = arg->exited;
    f->sleep_ns = arg->sleep_ns;
    f->out_status = 0;
    keel_coro_frame_link(ctx, &f->hdr, scope_sleep_child_resume, scope_sleep_child_destroy,
                         "test.scope_sleep_child", sizeof(*f), flags);
    return &f->hdr;
}

static void test_scope_child_long_sleep_fail_fast_cancel(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int64_t mgr = keel_vthread_isolated_create(2, 64);
    require(mgr != 0, "vthread manager create failed");
    int64_t scope = keel_vthread_scope_create(mgr, 0);
    require(scope != 0, "vthread scope create failed");

    keel_atomic_i64_t started = {0};
    keel_atomic_i64_t saw_canceled = {0};
    keel_atomic_i64_t sleep_status = {0};
    keel_atomic_i64_t exited = {0};
    scope_sleep_child_arg_t arg = {
        .started = &started,
        .saw_canceled = &saw_canceled,
        .sleep_status = &sleep_status,
        .exited = &exited,
        .sleep_ns = INT64_C(10000000000), /* 10s */
    };
    int32_t child_out = 0;
    require(keel_vscope_spawn_stackless(scope, scope_sleep_child_init, &arg, &child_out) == KEEL_SPAWN_OK,
            "spawn long-sleeping scope child failed");

    const uint64_t wait_start = keel_monotonic_now_ns();
    while (keel_atomic_i64_load(&started, KEEL_MEM_ACQUIRE) == 0) {
        require(keel_monotonic_now_ns() - wait_start < UINT64_C(2000000000),
                "scope child never started");
        keel_wait_spin_yield();
    }
    const uint64_t cancel_t0 = keel_monotonic_now_ns();
    keel_vthread_scope_cancel(scope);
    (void)keel_vthread_scope_join(scope);
    const uint64_t elapsed_ns = keel_monotonic_now_ns() - cancel_t0;
    require(elapsed_ns < UINT64_C(2000000000),
            "long-sleeping scope child did not exit promptly on cancel");
    require(keel_atomic_i64_load(&exited, KEEL_MEM_ACQUIRE) == 1,
            "long-sleeping scope child did not exit");
    require(keel_atomic_i64_load(&saw_canceled, KEEL_MEM_ACQUIRE) == 1,
            "scope child did not observe keel_task_is_canceled()");
    require(keel_atomic_i64_load(&sleep_status, KEEL_MEM_ACQUIRE) == KEEL_IO_CANCELED,
            "cancelled scope child sleep did not return KEEL_IO_CANCELED");

    keel_vthread_scope_destroy(scope);
    require(keel_vthread_destroy_checked(mgr) == 0, "vthread destroy failed");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "scope child cancel leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "scope child cancel leaked frame slab bytes");
}

extern int32_t kova_vscope_spawn_stackless_sched(
    int64_t scope, keel_sl_sched_t* sched, keel_sl_init_fn_t init_fn, void* arg, void* out);

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t scope;
    keel_atomic_i64_t* join_armed;
    keel_atomic_i64_t* child_exited;
    keel_atomic_i64_t* parent_destroyed;
    keel_atomic_i64_t* child_exited_before_parent_destroy;
    keel_atomic_i64_t* join_parked;
    int32_t join_out;
} scope_join_parent_frame_t;

static int32_t scope_join_parent_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    scope_join_parent_frame_t* f = (scope_join_parent_frame_t*)h;
    if (h->state == 0) {
        keel_coro_frame_hdr_t* child = keel_sl_vscope_join_init(ctx, f->scope, &f->join_out);
        if (child) {
            h->state = 1;
            if (f->join_parked) {
                keel_atomic_i64_store(f->join_parked, 1, KEEL_MEM_RELEASE);
            }
            if (f->join_armed) {
                keel_atomic_i64_store(f->join_armed, 1, KEEL_MEM_RELEASE);
            }
            return KEEL_POLL_TAILCALL;
        }
    }
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t scope_join_parent_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    scope_join_parent_frame_t* f = (scope_join_parent_frame_t*)h;
    if (f->child_exited && f->child_exited_before_parent_destroy &&
        keel_atomic_i64_load(f->child_exited, KEEL_MEM_ACQUIRE) == 1) {
        keel_atomic_i64_store(f->child_exited_before_parent_destroy, 1, KEEL_MEM_RELEASE);
    }
    if (f->parent_destroyed) {
        keel_atomic_i64_store(f->parent_destroyed, 1, KEEL_MEM_RELEASE);
    }
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    int64_t scope;
    keel_atomic_i64_t* join_armed;
    keel_atomic_i64_t* child_exited;
    keel_atomic_i64_t* parent_destroyed;
    keel_atomic_i64_t* child_exited_before_parent_destroy;
    keel_atomic_i64_t* join_parked;
} scope_join_parent_arg_t;

static keel_coro_frame_hdr_t* scope_join_parent_init(keel_task_ctx_t* ctx, void* arg_ptr, void* out_ptr) {
    (void)out_ptr;
    scope_join_parent_arg_t* arg = (scope_join_parent_arg_t*)arg_ptr;
    uint32_t flags = 0;
    scope_join_parent_frame_t* f = (scope_join_parent_frame_t*)keel_task_frame_alloc(
        ctx, sizeof(*f), &flags);
    require(f != NULL, "scope_join_parent_frame_t alloc failed");
    memset(f, 0, sizeof(*f));
    f->scope = arg->scope;
    f->join_armed = arg->join_armed;
    f->child_exited = arg->child_exited;
    f->parent_destroyed = arg->parent_destroyed;
    f->child_exited_before_parent_destroy = arg->child_exited_before_parent_destroy;
    f->join_parked = arg->join_parked;
    keel_coro_frame_link(ctx, &f->hdr, scope_join_parent_resume, scope_join_parent_destroy,
                         "test.scope_join_parent", sizeof(*f), flags);
    return &f->hdr;
}

static void test_scope_join_external_destroy_cancels_and_drains(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int64_t child_mgr = keel_vthread_isolated_create(2, 64);
    keel_sl_sched_t* parent_sched = keel_sl_sched_create(2, 64);
    require(child_mgr != 0 && parent_sched != NULL, "manager/sched create failed");
    int64_t scope = keel_vthread_scope_create(child_mgr, 0);
    require(scope != 0, "scope create failed");

    keel_atomic_i64_t started = {0};
    keel_atomic_i64_t saw_canceled = {0};
    keel_atomic_i64_t sleep_status = {0};
    keel_atomic_i64_t child_exited = {0};
    scope_sleep_child_arg_t child_arg = {
        .started = &started,
        .saw_canceled = &saw_canceled,
        .sleep_status = &sleep_status,
        .exited = &child_exited,
        .sleep_ns = INT64_C(10000000000),
    };
    int32_t child_out = 0;
    require(keel_vscope_spawn_stackless(scope, scope_sleep_child_init, &child_arg, &child_out) == KEEL_SPAWN_OK,
            "spawn child failed");

    const uint64_t t0 = keel_monotonic_now_ns();
    while (keel_atomic_i64_load(&started, KEEL_MEM_ACQUIRE) == 0) {
        require(keel_monotonic_now_ns() - t0 < UINT64_C(2000000000), "child did not start");
        keel_wait_spin_yield();
    }

    keel_atomic_i64_t join_armed = {0};
    keel_atomic_i64_t parent_destroyed = {0};
    keel_atomic_i64_t child_exited_before_parent_destroy = {0};
    keel_atomic_i64_t join_parked = {0};
    scope_join_parent_arg_t parent_arg = {
        .scope = scope,
        .join_armed = &join_armed,
        .child_exited = &child_exited,
        .parent_destroyed = &parent_destroyed,
        .child_exited_before_parent_destroy = &child_exited_before_parent_destroy,
        .join_parked = &join_parked,
    };
    require(keel_sl_sched_spawn_frame(parent_sched, scope_join_parent_init, &parent_arg, NULL) == KEEL_SPAWN_OK,
            "spawn parent join task failed");

    /* Wait for the join operation and confirm the parent remains parked. */
    const uint64_t join_wait_start = keel_monotonic_now_ns();
    while (keel_atomic_i64_load(&join_armed, KEEL_MEM_ACQUIRE) == 0 ||
           keel_atomic_i64_load(&join_parked, KEEL_MEM_ACQUIRE) == 0) {
        require(keel_monotonic_now_ns() - join_wait_start < UINT64_C(2000000000),
                "parent did not park in scope join");
        keel_wait_spin_yield();
    }
    const int64_t park_confirm_deadline =
        (int64_t)keel_monotonic_now_ns() + INT64_C(5000000);
    require(keel_sl_sched_wait_idle(parent_sched, park_confirm_deadline) == 0,
            "scope join parent drained before external destroy");

    /* Externally destroy parent scheduler while parent is parked in scope join. */
    keel_sl_sched_destroy(parent_sched);

    require(keel_atomic_i64_load(&child_exited, KEEL_MEM_ACQUIRE) == 1,
            "external destroy of scope join must cancel and drain active child");
    require(keel_atomic_i64_load(&parent_destroyed, KEEL_MEM_ACQUIRE) == 1,
            "parent frame destroy_fn must run");
    require(keel_atomic_i64_load(&child_exited_before_parent_destroy, KEEL_MEM_ACQUIRE) == 1,
            "parent frame must remain alive until child releases scope");

    keel_vthread_scope_destroy(scope);
    require(keel_vthread_destroy_checked(child_mgr) == 0, "child manager destroy failed");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "scope join external destroy leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "scope join external destroy leaked frame slab bytes");
}

static void test_scope_join_shared_sched_unstarted_child_destroy(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int64_t mgr = keel_vthread_isolated_create(1, 64);
    require(mgr != 0, "backing manager create failed");

    /* Subcase 1: local scheduler with parked join parent + unstarted (m23_started == 0) scope children. */
    {
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        keel_sl_sched_t* local = keel_sl_sched_create_local(64);
        require(scope != 0 && local != NULL, "local unstarted child setup failed");

        keel_atomic_i64_t join_armed = {0};
        keel_atomic_i64_t parent_destroyed = {0};
        keel_atomic_i64_t child_started = {0};
        scope_join_parent_arg_t parent_arg = {
            .scope = scope,
            .join_armed = &join_armed,
            .child_exited = NULL,
            .parent_destroyed = &parent_destroyed,
            .child_exited_before_parent_destroy = NULL,
        };
        scope_sleep_child_arg_t child_arg = {
            .started = &child_started,
            .saw_canceled = NULL,
            .sleep_status = NULL,
            .exited = NULL,
            .sleep_ns = INT64_C(10000000000),
        };
        int32_t out0 = 0, out1 = 0;
        require(keel_sl_sched_spawn_frame(local, scope_join_parent_init, &parent_arg, NULL) == KEEL_SPAWN_OK,
                "spawn local parent failed");
        require(kova_vscope_spawn_stackless_sched(scope, local, scope_sleep_child_init, &child_arg, &out0) ==
                    KEEL_SPAWN_OK,
                "spawn local unstarted child 0 failed");
        require(kova_vscope_spawn_stackless_sched(scope, local, scope_sleep_child_init, &child_arg, &out1) ==
                    KEEL_SPAWN_OK,
                "spawn local unstarted child 1 failed");

        /* Step once: parent enters SL_WAITOP_VSCOPE_JOIN and parks; both children stay unstarted in S_READY. */
        require(kova_sl_local_step(local) == 1, "local step for parent join failed");
        require(keel_atomic_i64_load(&join_armed, KEEL_MEM_ACQUIRE) == 1,
                "local parent did not arm scope join");
        require(keel_atomic_i64_load(&child_started, KEEL_MEM_ACQUIRE) == 0,
                "local children should still be unstarted before destroy");

        keel_sl_sched_destroy(local);
        require(keel_atomic_i64_load(&parent_destroyed, KEEL_MEM_ACQUIRE) == 1,
                "local parent frame must be destroyed");
        require(keel_atomic_i64_load(&child_started, KEEL_MEM_ACQUIRE) == 0,
                "unstarted local scope children must be aborted without running");
        const uint64_t t0 = keel_monotonic_now_ns();
        (void)keel_vthread_scope_join(scope);
        require(keel_monotonic_now_ns() - t0 < UINT64_C(1000000000),
                "scope join hung after local destroy of unstarted children");
        keel_vthread_scope_destroy(scope);
    }

    /* Subcase 2: multi-worker scheduler sharing join parent, running child, and unstarted child. */
    {
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 64);
        require(scope != 0 && sched != NULL, "multi-worker shared sched setup failed");

        keel_atomic_i64_t running_started = {0};
        keel_atomic_i64_t running_exited = {0};
        scope_sleep_child_arg_t running_arg = {
            .started = &running_started,
            .saw_canceled = NULL,
            .sleep_status = NULL,
            .exited = &running_exited,
            .sleep_ns = INT64_C(10000000000),
        };
        int32_t out_run = 0;
        require(kova_vscope_spawn_stackless_sched(scope, sched, scope_sleep_child_init, &running_arg, &out_run) ==
                    KEEL_SPAWN_OK,
                "spawn shared running child failed");
        const uint64_t t0 = keel_monotonic_now_ns();
        while (keel_atomic_i64_load(&running_started, KEEL_MEM_ACQUIRE) == 0) {
            require(keel_monotonic_now_ns() - t0 < UINT64_C(2000000000),
                    "shared running child did not start");
            keel_wait_spin_yield();
        }

        keel_atomic_i64_t join_armed = {0};
        keel_atomic_i64_t parent_destroyed = {0};
        scope_join_parent_arg_t parent_arg = {
            .scope = scope,
            .join_armed = &join_armed,
            .child_exited = NULL,
            .parent_destroyed = &parent_destroyed,
            .child_exited_before_parent_destroy = NULL,
        };
        require(keel_sl_sched_spawn_frame(sched, scope_join_parent_init, &parent_arg, NULL) == KEEL_SPAWN_OK,
                "spawn shared parent join failed");
        const uint64_t t1 = keel_monotonic_now_ns();
        while (keel_atomic_i64_load(&join_armed, KEEL_MEM_ACQUIRE) == 0) {
            require(keel_monotonic_now_ns() - t1 < UINT64_C(2000000000),
                    "shared parent did not arm scope join");
            keel_wait_spin_yield();
        }
        spin_until_ns(keel_monotonic_now_ns() + UINT64_C(2000000));

        scope_sleep_child_arg_t late_arg = {
            .started = NULL,
            .saw_canceled = NULL,
            .sleep_status = NULL,
            .exited = NULL,
            .sleep_ns = INT64_C(10000000000),
        };
        int32_t out_late = 0;
        (void)kova_vscope_spawn_stackless_sched(scope, sched, scope_sleep_child_init, &late_arg, &out_late);
        keel_sl_sched_destroy(sched);

        require(keel_atomic_i64_load(&parent_destroyed, KEEL_MEM_ACQUIRE) == 1,
                "shared multi-worker parent frame must be destroyed");
        const uint64_t t2 = keel_monotonic_now_ns();
        (void)keel_vthread_scope_join(scope);
        require(keel_monotonic_now_ns() - t2 < UINT64_C(1000000000),
                "scope join hung after multi-worker shared scheduler destroy");
        keel_vthread_scope_destroy(scope);
    }

    require(keel_vthread_destroy_checked(mgr) == 0, "backing manager destroy failed");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "shared sched unstarted child destroy leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "shared sched unstarted child destroy leaked frame slab bytes");
}

static void test_scope_cancel_concurrent_with_child_init(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int64_t mgr = keel_vthread_isolated_create(2, 128);
    require(mgr != 0, "manager create failed");

    for (int iter = 0; iter < 64; ++iter) {
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        require(scope != 0, "scope create failed");
        keel_atomic_i64_t exited = {0};
        scope_sleep_child_arg_t arg = {
            .started = NULL,
            .saw_canceled = NULL,
            .sleep_status = NULL,
            .exited = &exited,
            .sleep_ns = INT64_C(5000000000),
        };
        int32_t out0 = 0, out1 = 0;
        int64_t admitted = 0;
        if (keel_vscope_spawn_stackless(scope, scope_sleep_child_init, &arg, &out0) == KEEL_SPAWN_OK) {
            ++admitted;
        }
        if ((iter & 1) == 0) {
            keel_vthread_scope_cancel(scope);
        }
        if (keel_vscope_spawn_stackless(scope, scope_sleep_child_init, &arg, &out1) == KEEL_SPAWN_OK) {
            ++admitted;
        }
        if ((iter & 1) != 0) {
            keel_vthread_scope_cancel(scope);
        }
        const uint64_t t0 = keel_monotonic_now_ns();
        (void)keel_vthread_scope_join(scope);
        require(keel_monotonic_now_ns() - t0 < UINT64_C(2000000000),
                "concurrent cancel + child init hung in scope join");
        require(keel_atomic_i64_load(&exited, KEEL_MEM_ACQUIRE) == admitted,
                "all admitted scope children must exit before scope join returns");
        keel_vthread_scope_destroy(scope);
    }

    require(keel_vthread_destroy_checked(mgr) == 0, "manager destroy failed");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "concurrent cancel/init leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "concurrent cancel/init leaked frame slab bytes");
}

#if !defined(_WIN32)
typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_atomic_i64_t* pinned_ready;
    keel_atomic_i64_t* owner_tid;
    keel_atomic_i64_t* destroy_tid;
    keel_atomic_i64_t* destroyed;
    int32_t sleep_out;
    bool yield_loop;
} pinned_destroy_frame_t;

static int32_t pinned_destroy_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    pinned_destroy_frame_t* f = (pinned_destroy_frame_t*)h;
    if (h->state == 0) {
        keel_sl_pin_current();
        keel_atomic_i64_store(f->owner_tid, (int64_t)(uintptr_t)pthread_self(), KEEL_MEM_RELEASE);
        keel_atomic_i64_store(f->pinned_ready, 1, KEEL_MEM_RELEASE);
        if (f->yield_loop) {
            keel_coro_frame_hdr_t* child = keel_sl_yield_init(ctx, NULL);
            if (child) {
                h->state = 1;
                return KEEL_POLL_TAILCALL;
            }
        } else {
            keel_coro_frame_hdr_t* child = keel_sl_sleep_init(ctx, INT64_C(5000000), &f->sleep_out);
            if (child) {
                h->state = 1;
                return KEEL_POLL_TAILCALL;
            }
        }
    }
    if (f->yield_loop) {
        keel_coro_frame_hdr_t* child = keel_sl_yield_init(ctx, NULL);
        if (child) {
            h->state = 1;
            return KEEL_POLL_TAILCALL;
        }
    }
    /* Re-park so scheduler destroy catches it either waking or ready. */
    keel_coro_frame_hdr_t* child = keel_sl_sleep_init(ctx, INT64_C(5000000000), &f->sleep_out);
    if (child) {
        h->state = 2;
        return KEEL_POLL_TAILCALL;
    }
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t pinned_destroy_fn(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    pinned_destroy_frame_t* f = (pinned_destroy_frame_t*)h;
    keel_atomic_i64_store(f->destroy_tid, (int64_t)(uintptr_t)pthread_self(), KEEL_MEM_RELEASE);
    keel_atomic_i64_fetch_add(f->destroyed, 1, KEEL_MEM_RELEASE);
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    keel_atomic_i64_t* pinned_ready;
    keel_atomic_i64_t* owner_tid;
    keel_atomic_i64_t* destroy_tid;
    keel_atomic_i64_t* destroyed;
    bool yield_loop;
} pinned_destroy_arg_t;

static keel_coro_frame_hdr_t* pinned_destroy_init(keel_task_ctx_t* ctx, void* arg_ptr, void* out_ptr) {
    (void)out_ptr;
    pinned_destroy_arg_t* arg = (pinned_destroy_arg_t*)arg_ptr;
    uint32_t flags = 0;
    pinned_destroy_frame_t* f = (pinned_destroy_frame_t*)keel_task_frame_alloc(
        ctx, sizeof(*f), &flags);
    require(f != NULL, "pinned_destroy_frame_t alloc failed");
    memset(f, 0, sizeof(*f));
    f->pinned_ready = arg->pinned_ready;
    f->owner_tid = arg->owner_tid;
    f->destroy_tid = arg->destroy_tid;
    f->destroyed = arg->destroyed;
    f->yield_loop = arg->yield_loop;
    keel_coro_frame_link(ctx, &f->hdr, pinned_destroy_resume, pinned_destroy_fn,
                         "test.pinned_destroy", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t scope;
    keel_atomic_i64_t* join_armed;
    keel_atomic_i64_t* owner_tid;
    keel_atomic_i64_t* destroy_tid;
    keel_atomic_i64_t* child_exited;
    keel_atomic_i64_t* child_exited_before_parent_destroy;
    keel_atomic_i64_t* destroyed;
    int32_t join_out;
} pinned_scope_join_frame_t;

static int32_t pinned_scope_join_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    pinned_scope_join_frame_t* f = (pinned_scope_join_frame_t*)h;
    if (h->state == 0) {
        keel_sl_pin_current();
        keel_atomic_i64_store(f->owner_tid, (int64_t)(uintptr_t)pthread_self(), KEEL_MEM_RELEASE);
        keel_coro_frame_hdr_t* child = keel_sl_vscope_join_init(ctx, f->scope, &f->join_out);
        if (child) {
            h->state = 1;
            keel_atomic_i64_store(f->join_armed, 1, KEEL_MEM_RELEASE);
            return KEEL_POLL_TAILCALL;
        }
    }
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t pinned_scope_join_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    pinned_scope_join_frame_t* f = (pinned_scope_join_frame_t*)h;
    if (keel_atomic_i64_load(f->child_exited, KEEL_MEM_ACQUIRE) == 1) {
        keel_atomic_i64_store(f->child_exited_before_parent_destroy, 1, KEEL_MEM_RELEASE);
    }
    keel_atomic_i64_store(f->destroy_tid, (int64_t)(uintptr_t)pthread_self(), KEEL_MEM_RELEASE);
    keel_atomic_i64_fetch_add(f->destroyed, 1, KEEL_MEM_RELEASE);
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    int64_t scope;
    keel_atomic_i64_t* join_armed;
    keel_atomic_i64_t* owner_tid;
    keel_atomic_i64_t* destroy_tid;
    keel_atomic_i64_t* child_exited;
    keel_atomic_i64_t* child_exited_before_parent_destroy;
    keel_atomic_i64_t* destroyed;
} pinned_scope_join_arg_t;

static keel_coro_frame_hdr_t* pinned_scope_join_init(
    keel_task_ctx_t* ctx, void* arg_ptr, void* out_ptr) {
    (void)out_ptr;
    pinned_scope_join_arg_t* arg = (pinned_scope_join_arg_t*)arg_ptr;
    uint32_t flags = 0;
    pinned_scope_join_frame_t* f = (pinned_scope_join_frame_t*)keel_task_frame_alloc(
        ctx, sizeof(*f), &flags);
    require(f != NULL, "pinned_scope_join_frame_t alloc failed");
    memset(f, 0, sizeof(*f));
    f->scope = arg->scope;
    f->join_armed = arg->join_armed;
    f->owner_tid = arg->owner_tid;
    f->destroy_tid = arg->destroy_tid;
    f->child_exited = arg->child_exited;
    f->child_exited_before_parent_destroy = arg->child_exited_before_parent_destroy;
    f->destroyed = arg->destroyed;
    keel_coro_frame_link(ctx, &f->hdr, pinned_scope_join_resume, pinned_scope_join_destroy,
                         "test.pinned_scope_join", sizeof(*f), flags);
    return &f->hdr;
}

static void test_pinned_task_woken_into_scheduler_destroy(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();

    /* Subcase 1: pinned task already in S_READY / waking when scheduler destroy hits. */
    for (int iter = 0; iter < 16; ++iter) {
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 64);
        require(sched != NULL, "pinned destroy sched create failed");
        keel_atomic_i64_t pinned_ready = {0};
        keel_atomic_i64_t owner_tid = {0};
        keel_atomic_i64_t destroy_tid = {0};
        keel_atomic_i64_t destroyed = {0};
        pinned_destroy_arg_t arg = {
            .pinned_ready = &pinned_ready,
            .owner_tid = &owner_tid,
            .destroy_tid = &destroy_tid,
            .destroyed = &destroyed,
            .yield_loop = (iter & 1) == 0,
        };
        require(keel_sl_sched_spawn_frame(sched, pinned_destroy_init, &arg, NULL) == KEEL_SPAWN_OK,
                "spawn pinned task failed");
        const uint64_t t0 = keel_monotonic_now_ns();
        while (keel_atomic_i64_load(&pinned_ready, KEEL_MEM_ACQUIRE) == 0) {
            require(keel_monotonic_now_ns() - t0 < UINT64_C(2000000000),
                    "pinned task did not start");
            keel_wait_spin_yield();
        }
        if ((iter & 1) != 0) {
            spin_until_ns(keel_monotonic_now_ns() + UINT64_C(5000000));
        }
        keel_sl_sched_destroy(sched);
        require(keel_atomic_i64_load(&destroyed, KEEL_MEM_ACQUIRE) == 1,
                "pinned task destroy_fn must run exactly once");
        require(keel_atomic_i64_load(&destroy_tid, KEEL_MEM_ACQUIRE) ==
                keel_atomic_i64_load(&owner_tid, KEEL_MEM_ACQUIRE),
                "pinned task destroy_fn must run on its bound owner worker");
    }

    /* Subcase 2: pinned parent in DESTROY_PARKED scope drain wakes and destroys on bound owner worker. */
    for (int iter = 0; iter < 4; ++iter) {
        int64_t child_mgr = keel_vthread_isolated_create(2, 64);
        keel_sl_sched_t* parent_sched = keel_sl_sched_create(2, 64);
        require(child_mgr != 0 && parent_sched != NULL, "pinned drain setup failed");
        int64_t scope = keel_vthread_scope_create(child_mgr, 0);
        require(scope != 0, "pinned drain scope create failed");

        keel_atomic_i64_t child_started = {0};
        keel_atomic_i64_t child_exited = {0};
        scope_sleep_child_arg_t child_arg = {
            .started = &child_started,
            .saw_canceled = NULL,
            .sleep_status = NULL,
            .exited = &child_exited,
            .sleep_ns = INT64_C(10000000000),
        };
        int32_t child_out = 0;
        require(keel_vscope_spawn_stackless(scope, scope_sleep_child_init, &child_arg, &child_out) ==
                    KEEL_SPAWN_OK,
                "spawn pinned drain child failed");
        const uint64_t t0 = keel_monotonic_now_ns();
        while (keel_atomic_i64_load(&child_started, KEEL_MEM_ACQUIRE) == 0) {
            require(keel_monotonic_now_ns() - t0 < UINT64_C(2000000000),
                    "pinned drain child did not start");
            keel_wait_spin_yield();
        }

        keel_atomic_i64_t join_armed = {0};
        keel_atomic_i64_t owner_tid = {0};
        keel_atomic_i64_t destroy_tid = {0};
        keel_atomic_i64_t child_exited_before_parent_destroy = {0};
        keel_atomic_i64_t destroyed = {0};
        pinned_scope_join_arg_t parent_arg = {
            .scope = scope,
            .join_armed = &join_armed,
            .owner_tid = &owner_tid,
            .destroy_tid = &destroy_tid,
            .child_exited = &child_exited,
            .child_exited_before_parent_destroy = &child_exited_before_parent_destroy,
            .destroyed = &destroyed,
        };
        require(keel_sl_sched_spawn_frame(parent_sched, pinned_scope_join_init, &parent_arg, NULL) ==
                    KEEL_SPAWN_OK,
                "spawn pinned drain parent failed");
        const uint64_t t1 = keel_monotonic_now_ns();
        while (keel_atomic_i64_load(&join_armed, KEEL_MEM_ACQUIRE) == 0) {
            require(keel_monotonic_now_ns() - t1 < UINT64_C(2000000000),
                    "pinned drain parent did not arm scope join");
            keel_wait_spin_yield();
        }
        spin_until_ns(keel_monotonic_now_ns() + UINT64_C(2000000));

        keel_sl_sched_destroy(parent_sched);
        require(keel_atomic_i64_load(&child_exited, KEEL_MEM_ACQUIRE) == 1,
                "pinned drain must cancel and drain active child");
        require(keel_atomic_i64_load(&child_exited_before_parent_destroy, KEEL_MEM_ACQUIRE) == 1,
                "pinned parent frame must stay alive until child exits");
        require(keel_atomic_i64_load(&destroyed, KEEL_MEM_ACQUIRE) == 1,
                "pinned drain parent destroy_fn must run exactly once");
        require(keel_atomic_i64_load(&destroy_tid, KEEL_MEM_ACQUIRE) ==
                keel_atomic_i64_load(&owner_tid, KEEL_MEM_ACQUIRE),
                "pinned drain parent destroy_fn must run on bound owner worker");

        keel_vthread_scope_destroy(scope);
        require(keel_vthread_destroy_checked(child_mgr) == 0, "pinned drain child manager destroy failed");
    }

    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "pinned task destroy leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "pinned task destroy leaked frame slab bytes");
}
#endif


#if !defined(_WIN32)
typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    int remaining;
    bool pin;
    uint64_t pinned_tid;
    int* completed;
} mixed_pin_coro;

static void mixed_pin_coro_resume(void* handle) {
    mixed_pin_coro* task = handle;
    if (task->pin && task->pinned_tid == 0) {
        keel_sl_pin_current();
        task->pinned_tid = kova_core_os_thread_id();
    } else if (task->pin) {
        require(kova_core_os_thread_id() == task->pinned_tid,
                "pinned task resumed on different worker thread");
    }
    if (task->remaining > 0) {
        task->remaining -= 1;
        return;
    }
    __atomic_fetch_add(task->completed, 1, __ATOMIC_RELEASE);
    task->resume = NULL;
}

static void mixed_pin_coro_destroy(void* handle) {
    free(handle);
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    keel_mpmc_chan_t* chan;
    int64_t received;
    bool waiting;
    int* armed_count;
    int* destroyed;
} park_shutdown_coro;

static void park_shutdown_coro_resume(void* handle) {
    park_shutdown_coro* task = handle;
    if (task->waiting) {
        task->resume = NULL;
        return;
    }
    int32_t st = keel_sl_chan_recv_try((intptr_t)task->chan, (intptr_t)&task->received);
    if (st == KEEL_SL_PENDING) {
        int32_t armed = keel_sl_chan_recv_arm((intptr_t)task->chan, (intptr_t)&task->received);
        if (armed == KEEL_SL_PENDING) {
            task->waiting = true;
            __atomic_fetch_add(task->armed_count, 1, __ATOMIC_RELEASE);
            return;
        }
    }
    task->resume = NULL;
}

static void park_shutdown_coro_destroy(void* handle) {
    park_shutdown_coro* task = handle;
    __atomic_fetch_add(task->destroyed, 1, __ATOMIC_RELEASE);
    free(task);
}

static void test_mixed_pinned_and_unpinned_multiworker_and_parked_shutdown(void) {
    // 1) Mixed pinned and unpinned tasks across 4 workers
    keel_sl_sched_t* sched = keel_sl_sched_create(4, 128);
    require(sched != NULL, "mixed pin scheduler creation failed");
    int completed = 0;
    const int total = 48;
    for (int i = 0; i < total; ++i) {
        mixed_pin_coro* task = malloc(sizeof(*task));
        require(task != NULL, "mixed pin task allocation failed");
        *task = (mixed_pin_coro){
            mixed_pin_coro_resume, mixed_pin_coro_destroy,
            16, (i % 2) == 0, 0, &completed
        };
        require(keel_sl_sched_spawn(sched, coro_entry, task) == KEEL_SPAWN_OK,
                "mixed pin task spawn failed");
    }
    const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000000);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1,
            "mixed pinned/unpinned scheduler did not drain");
    require(__atomic_load_n(&completed, __ATOMIC_ACQUIRE) == total,
            "not all mixed pinned/unpinned tasks completed");
    keel_sl_sched_destroy(sched);

    // 2) Concurrent keel_sl_sched_destroy while tasks transition into pure PARKED state
    for (int round = 0; round < 16; ++round) {
        keel_sl_sched_t* s2 = keel_sl_sched_create(4, 64);
        require(s2 != NULL, "park shutdown scheduler creation failed");
        keel_mpmc_chan_t* ch = keel_mpmc_chan_create(0);
        require(ch != NULL, "park shutdown channel creation failed");
        int armed_count = 0;
        int destroyed = 0;
        const int n = 8;
        for (int i = 0; i < n; ++i) {
            park_shutdown_coro* t = malloc(sizeof(*t));
            require(t != NULL, "park shutdown task allocation failed");
            *t = (park_shutdown_coro){
                park_shutdown_coro_resume, park_shutdown_coro_destroy,
                ch, 0, false, &armed_count, &destroyed
            };
            require(keel_sl_sched_spawn(s2, coro_entry, t) == KEEL_SPAWN_OK,
                    "park shutdown task spawn failed");
        }
        // Wait until all tasks have armed their wait and are transitioning into PARKED
        while (__atomic_load_n(&armed_count, __ATOMIC_ACQUIRE) < n) {
            struct timespec ts = { 0, 50000 };
            nanosleep(&ts, NULL);
        }
        // Destroy concurrently while tasks finish entering/settling in PARKED (exercises S_SHUTDOWN guard)
        keel_sl_sched_destroy(s2);
        require(__atomic_load_n(&destroyed, __ATOMIC_ACQUIRE) == n,
                "parked tasks were not all destroyed on concurrent shutdown");
        keel_mpmc_chan_destroy(ch);
    }
}
#endif

typedef struct {
    int64_t recv_fd;
    int64_t send_fd;
    int64_t port;
    char received[16];
    bool parked;
    bool done;
} udp_sl_test_ctx_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    udp_sl_test_ctx_t* t;
    int64_t io_res;
    bool is_sender;
} udp_sl_coro_frame_t;

static int32_t udp_sl_coro_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    udp_sl_coro_frame_t* f = (udp_sl_coro_frame_t*)h;
    if (!f->is_sender) {
        switch (h->state) {
        case 0:
            h->state = 1;
            if (keel_sl_udp_recv_bytes_init(ctx, f->t->recv_fd, f->t->received,
                                            (int64_t)sizeof(f->t->received), &f->io_res)) {
                f->t->parked = true;
                return KEEL_POLL_TAILCALL;
            }
            /* fallthrough */
        case 1:
            require(f->io_res == 4 && memcmp(f->t->received, "ping", 4) == 0,
                    "stackless udp_recv_bytes expected 4-byte 'ping', got %" PRId64, f->io_res);
            h->state = 2;
            if (keel_sl_udp_recv_bytes_init(ctx, f->t->recv_fd, NULL, 0, &f->io_res))
                return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 2:
            require(f->io_res == 0,
                    "stackless udp_recv_bytes empty NULL-buf expected 0, got %" PRId64, f->io_res);
            f->t->done = true;
            break;
        }
    } else {
        switch (h->state) {
        case 0:
            h->state = 1;
            if (keel_sl_yield_init(ctx, NULL)) return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 1:
            require(keel_udp_send_to_loopback(f->t->send_fd, f->t->port, "ping", 4) == 4,
                    "udp_send_to_loopback 'ping' failed");
            h->state = 2;
            if (keel_sl_yield_init(ctx, NULL)) return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 2:
            require(keel_udp_send_to_loopback(f->t->send_fd, f->t->port, NULL, 0) == 0,
                    "udp_send_to_loopback empty failed");
            break;
        }
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t udp_sl_coro_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* udp_sl_recv_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    udp_sl_coro_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "udp_sl_recv frame alloc failed");
    memset(f, 0, sizeof(*f));
    f->t = (udp_sl_test_ctx_t*)raw_arg;
    f->is_sender = false;
    keel_coro_frame_link(ctx, &f->hdr, udp_sl_coro_resume, udp_sl_coro_destroy,
                         "udp_sl_recv", sizeof(*f), flags);
    return &f->hdr;
}

static keel_coro_frame_hdr_t* udp_sl_send_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    udp_sl_coro_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "udp_sl_send frame alloc failed");
    memset(f, 0, sizeof(*f));
    f->t = (udp_sl_test_ctx_t*)raw_arg;
    f->is_sender = true;
    keel_coro_frame_link(ctx, &f->hdr, udp_sl_coro_resume, udp_sl_coro_destroy,
                         "udp_sl_send", sizeof(*f), flags);
    return &f->hdr;
}

static void test_udp_recv_bytes_stackless_suspend_and_empty(void) {
    int64_t recv_fd = keel_udp_bind_loopback(0);
    int64_t send_fd = keel_udp_bind_loopback(0);
    require(recv_fd >= 0 && send_fd >= 0, "udp_bind_loopback failed");
    int64_t port = keel_udp_local_port(recv_fd);
    require(port > 0, "udp_local_port failed");

    /* Single-worker scheduler: blocking recv would deadlock before sender runs. */
    keel_sl_sched_t* sched = keel_sl_sched_create(1, 0);
    require(sched != NULL, "udp stackless scheduler creation failed");
    udp_sl_test_ctx_t t = { .recv_fd = recv_fd, .send_fd = send_fd, .port = port };
    require(keel_sl_sched_spawn_frame(sched, udp_sl_recv_init, &t, NULL) == 0,
            "spawn udp_sl_recv failed");
    require(keel_sl_sched_spawn_frame(sched, udp_sl_send_init, &t, NULL) == 0,
            "spawn udp_sl_send failed");
    const int64_t deadline = (int64_t)keel_monotonic_now_ns() + INT64_C(5000000000);
    require(keel_sl_sched_wait_idle(sched, deadline) == 1,
            "udp stackless single-worker scheduler did not drain");
    require(t.parked && t.done, "udp_sl_recv must suspend/park and complete");
    keel_sl_sched_destroy(sched);

    /* Direct C ABI call with NULL buffer and length 0 must receive empty datagram cleanly. */
    require(keel_udp_send_to_loopback(send_fd, port, NULL, 0) == 0,
            "sync udp_send_to_loopback empty failed");
    require(keel_udp_recv_bytes(recv_fd, NULL, 0) == 0,
            "sync keel_udp_recv_bytes(NULL, 0) failed");
    keel_udp_close(send_fd);
    keel_udp_close(recv_fd);
}


typedef struct {
    keel_os_mutex_t mu;
    keel_os_cond_t cv;
    bool started;
    bool release;
    uint64_t magic;
    keel_atomic_i64_t runs;
    keel_atomic_i64_t magic_ok;
} sl_offload_cancel_gate_t;

static const uint64_t SL_OFFLOAD_BORROW_MAGIC = UINT64_C(0x5A17C0DECAFEBABE);

static void sl_pause_1ms(void) {
    keel_os_mutex_t mu;
    keel_os_cond_t cv;
    require(keel_os_mutex_init(&mu), "pause mutex init failed");
    require(keel_os_cond_init(&cv), "pause cond init failed");
    keel_os_mutex_lock(&mu);
    (void)keel_os_cond_wait(&cv, &mu, keel_monotonic_now_ns() + UINT64_C(1000000));
    keel_os_mutex_unlock(&mu);
    keel_os_cond_destroy(&cv);
    keel_os_mutex_destroy(&mu);
}

static void sl_gate_pause_1ms(sl_offload_cancel_gate_t* gate) {
    keel_os_mutex_lock(&gate->mu);
    (void)keel_os_cond_wait(&gate->cv, &gate->mu, keel_monotonic_now_ns() + UINT64_C(1000000));
    keel_os_mutex_unlock(&gate->mu);
}

static int64_t sl_offload_cancel_gate_worker(void* raw) {
    sl_offload_cancel_gate_t* gate = (sl_offload_cancel_gate_t*)raw;
    keel_os_mutex_lock(&gate->mu);
    gate->started = true;
    keel_os_cond_broadcast(&gate->cv);
    while (!gate->release) {
        keel_os_cond_wait(&gate->cv, &gate->mu, 0);
    }
    const bool ok = gate->magic == SL_OFFLOAD_BORROW_MAGIC;
    keel_os_mutex_unlock(&gate->mu);
    if (ok) keel_atomic_i64_fetch_add(&gate->magic_ok, 1, KEEL_MEM_ACQ_REL);
    keel_atomic_i64_fetch_add(&gate->runs, 1, KEEL_MEM_ACQ_REL);
    return 42;
}

static int64_t sl_offload_must_not_run_worker(void* raw) {
    keel_atomic_i64_t* runs = (keel_atomic_i64_t*)raw;
    keel_atomic_i64_fetch_add(runs, 1, KEEL_MEM_ACQ_REL);
    return 99;
}

static void sl_gate_init(sl_offload_cancel_gate_t* gate) {
    memset(gate, 0, sizeof(*gate));
    require(keel_os_mutex_init(&gate->mu), "gate mutex init failed");
    require(keel_os_cond_init(&gate->cv), "gate cond init failed");
    gate->magic = SL_OFFLOAD_BORROW_MAGIC;
}

static void sl_gate_wait_started(sl_offload_cancel_gate_t* gate) {
    keel_os_mutex_lock(&gate->mu);
    while (!gate->started) {
        keel_os_cond_wait(&gate->cv, &gate->mu, 0);
    }
    keel_os_mutex_unlock(&gate->mu);
}

static void sl_gate_release(sl_offload_cancel_gate_t* gate) {
    keel_os_mutex_lock(&gate->mu);
    gate->release = true;
    keel_os_cond_broadcast(&gate->cv);
    keel_os_mutex_unlock(&gate->mu);
}

static void sl_gate_destroy(sl_offload_cancel_gate_t* gate) {
    gate->magic = 0;
    keel_os_cond_destroy(&gate->cv);
    keel_os_mutex_destroy(&gate->mu);
}

static void test_reactor_ambient_cancel_no_repark(void) {
    keel_reactor_t* reactor = keel_reactor_create();
    require(reactor != NULL, "reactor creation failed");

    keel_task_ctx_t* ctx = keel_task_ctx_create(64u * 1024u);
    require(ctx != NULL, "task ctx creation failed");
    keel_task_ctx_t* prev_ctx = keel_sl_swap_ctx(ctx);

    keel_cancel_state_t ambient;
    keel_cancel_init(&ambient, NULL, 0);
    keel_context_frame_t* cf = keel_current_frame();
    keel_cancel_state_t* prev_cancel = cf->cancel_state;
    cf->cancel_state = &ambient;

    /* 1. Reactor sleep: ambient cancel honored without re-entering KEEL_SL_PARK_REACTOR,
     *    while cancel shield and cleanup_depth != 0 prevent false cancellation. */
    int32_t sleep_out = -1;
    keel_coro_frame_hdr_t* sleep_frame = keel_sl_reactor_sleep_init(
        ctx, reactor, UINT64_C(10000000000), NULL, &sleep_out);
    require(sleep_frame != NULL, "reactor sleep init should return a frame");

    const int64_t susp0 = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "uncanceled reactor sleep should park");
    require(keel_sl_global_stats().suspends == susp0 + 1,
            "uncanceled reactor sleep should record one suspension");

    keel_cancel_trigger(&ambient);
    uint64_t prev_shield = keel_cancel_shield_enter(UINT64_MAX);
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "shielded reactor sleep must not cancel");
    require(keel_sl_global_stats().suspends == susp0 + 2,
            "shielded reactor sleep should remain parked");
    require(sleep_out == -1, "shielded reactor sleep must not write canceled status");
    keel_cancel_shield_leave(prev_shield);

    keel_sl_cleanup_claim();
    keel_sl_cleanup_enter();
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "cleanup-shielded reactor sleep must not cancel");
    require(keel_sl_global_stats().suspends == susp0 + 3,
            "cleanup-shielded reactor sleep should remain parked");
    require(sleep_out == -1, "cleanup-shielded reactor sleep must not write canceled status");
    keel_sl_cleanup_leave();
    keel_sl_cleanup_finish();

    const int64_t susp_before_cancel = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY,
            "canceled reactor sleep must complete immediately");
    require(keel_sl_global_stats().suspends == susp_before_cancel,
            "canceled reactor sleep must not re-enter KEEL_SL_PARK_REACTOR");
    require(sleep_out == (int32_t)KEEL_IO_CANCELED,
            "canceled reactor sleep must write KEEL_IO_CANCELED");

    /* 2. Explicit shielded cancel token isolates reactor sleep from ambient cancel,
     *    while still honoring explicit trigger of the shielded token itself. */
    keel_cancel_state_t explicit_shielded;
    keel_cancel_init_shielded(&explicit_shielded, 0);
    int32_t shielded_out = -1;
    keel_coro_frame_hdr_t* shielded_frame = keel_sl_reactor_sleep_init(
        ctx, reactor, UINT64_C(10000000000), &explicit_shielded, &shielded_out);
    require(shielded_frame != NULL, "shielded reactor sleep init should return a frame");

    const int64_t sh_susp0 = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "reactor sleep with explicit shielded token must ignore ambient cancel");
    require(keel_sl_global_stats().suspends == sh_susp0 + 1,
            "reactor sleep with explicit shielded token should park");
    require(shielded_out == -1,
            "reactor sleep with explicit shielded token must not write canceled status");

    keel_cancel_trigger(&explicit_shielded);
    const uint64_t sh_deadline = keel_monotonic_now_ns() + UINT64_C(2000000000);
    while (keel_sl_trampoline_run(ctx) != KEEL_POLL_READY) {
        require(keel_monotonic_now_ns() < sh_deadline,
                "triggering explicit shielded token must cancel reactor sleep");
        sl_pause_1ms();
    }
    require(shielded_out == (int32_t)KEEL_IO_CANCELED,
            "explicitly canceled shielded reactor sleep must write KEEL_IO_CANCELED");

    /* 3. Direct frame resume + destroy_fn check on reactor sleep via dedicated ctx. */
    keel_task_ctx_t* direct_ctx = keel_task_ctx_create(64u * 1024u);
    require(direct_ctx != NULL, "direct task ctx creation failed");
    int32_t direct_out = -1;
    keel_coro_frame_hdr_t* direct_frame = keel_sl_reactor_sleep_init(
        direct_ctx, reactor, UINT64_C(10000000000), NULL, &direct_out);
    require(direct_frame != NULL, "direct reactor sleep init should return a frame");
    const int64_t susp_direct = keel_sl_global_stats().suspends;
    require(direct_frame->resume_fn(direct_frame, direct_ctx) == KEEL_POLL_READY,
            "direct canceled reactor sleep resume must return KEEL_POLL_READY");
    require(keel_sl_global_stats().suspends == susp_direct,
            "direct canceled reactor sleep must not park");
    require(direct_out == (int32_t)KEEL_IO_CANCELED,
            "direct canceled reactor sleep must write KEEL_IO_CANCELED");
    require(direct_frame->resume_fn == NULL && direct_frame->state == 0xFFFFFFFFu &&
                (direct_frame->flags & KEEL_CORO_HDR_COMPLETED) != 0,
            "canceled reactor frame must be marked completed");
    require(direct_frame->destroy_fn(direct_frame, direct_ctx) == KEEL_POLL_READY,
            "direct canceled reactor frame destroy_fn must return KEEL_POLL_READY");
    keel_task_ctx_free(direct_ctx);

#if !defined(_WIN32)
    /* 4. Reactor wait_fd: ambient cancel honored, shield respected, no re-park. */
    int fds[2] = {-1, -1};
    require(pipe(fds) == 0, "pipe creation failed");
    keel_cancel_state_t fd_ambient;
    keel_cancel_init(&fd_ambient, NULL, 0);
    cf->cancel_state = &fd_ambient;

    int32_t fd_out = -1;
    keel_coro_frame_hdr_t* fd_frame = keel_sl_reactor_wait_fd_init(
        ctx, reactor, (int64_t)fds[0], KEEL_REACTOR_READ, NULL, 0, &fd_out);
    require(fd_frame != NULL, "reactor wait_fd init should return a frame");

    const int64_t fd_susp0 = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "uncanceled reactor wait_fd should park");
    require(keel_sl_global_stats().suspends == fd_susp0 + 1,
            "uncanceled reactor wait_fd should record one suspension");

    keel_cancel_trigger(&fd_ambient);
    prev_shield = keel_cancel_shield_enter(UINT64_MAX);
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "shielded reactor wait_fd must not cancel");
    require(keel_sl_global_stats().suspends == fd_susp0 + 2,
            "shielded reactor wait_fd should remain parked");
    keel_cancel_shield_leave(prev_shield);

    const int64_t fd_susp_before_cancel = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY,
            "canceled reactor wait_fd must complete immediately");
    require(keel_sl_global_stats().suspends == fd_susp_before_cancel,
            "canceled reactor wait_fd must not re-enter KEEL_SL_PARK_REACTOR");
    require(fd_out == (int32_t)KEEL_IO_CANCELED,
            "canceled reactor wait_fd must write KEEL_IO_CANCELED");

    close(fds[0]);
    close(fds[1]);
#endif

    cf->cancel_state = prev_cancel;
    keel_sl_swap_ctx(prev_ctx);
    keel_task_ctx_free(ctx);
    keel_reactor_destroy(reactor);
}

static void test_offload_ambient_cancel_no_repark(void) {
    keel_offload_pool_t* pool = keel_offload_pool_create(1, 8);
    require(pool != NULL, "offload pool creation failed");

    sl_offload_cancel_gate_t blocker_gate;
    sl_gate_init(&blocker_gate);

    /* Occupy the single worker so queued-job cancellation is deterministic. */
    keel_task_ctx_t* blocker_ctx = keel_task_ctx_create(64u * 1024u);
    require(blocker_ctx != NULL, "blocker task ctx creation failed");
    int64_t blocker_res = 0;
    int32_t blocker_status = -1;
    keel_coro_frame_hdr_t* blocker_frame = keel_sl_offload_run_init(
        blocker_ctx, pool, sl_offload_cancel_gate_worker, &blocker_gate, NULL,
        &blocker_res, &blocker_status);
    require(blocker_frame != NULL, "blocker offload init failed");
    sl_gate_wait_started(&blocker_gate);

    keel_task_ctx_t* ctx = keel_task_ctx_create(64u * 1024u);
    require(ctx != NULL, "task ctx creation failed");
    keel_task_ctx_t* prev_ctx = keel_sl_swap_ctx(ctx);

    keel_cancel_state_t ambient;
    keel_cancel_init(&ambient, NULL, 0);
    keel_context_frame_t* cf = keel_current_frame();
    keel_cancel_state_t* prev_cancel = cf->cancel_state;
    cf->cancel_state = &ambient;

    /* 1. QUEUED offload job: respects cancel shield & cleanup_depth != 0, then cancels
     *    immediately on ambient cancel without re-parking or invoking callback. */
    keel_atomic_i64_t queued_runs = {0};
    int64_t queued_res = 777;
    int32_t queued_status = -1;
    keel_coro_frame_hdr_t* queued_frame = keel_sl_offload_run_init(
        ctx, pool, sl_offload_must_not_run_worker, &queued_runs, NULL,
        &queued_res, &queued_status);
    require(queued_frame != NULL, "queued offload run init should return a frame");

    const int64_t susp0 = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "uncanceled queued offload run should park");
    require(keel_sl_global_stats().suspends == susp0 + 1,
            "uncanceled queued offload run should record one suspension");

    keel_cancel_trigger(&ambient);
    uint64_t prev_shield = keel_cancel_shield_enter(UINT64_MAX);
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "shielded queued offload run must not cancel");
    require(keel_sl_global_stats().suspends == susp0 + 2,
            "shielded queued offload run should remain parked");
    require(queued_status == -1, "shielded queued offload run must not write canceled status");
    keel_cancel_shield_leave(prev_shield);

    keel_sl_cleanup_claim();
    keel_sl_cleanup_enter();
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "cleanup-shielded queued offload run must not cancel");
    require(keel_sl_global_stats().suspends == susp0 + 3,
            "cleanup-shielded queued offload run should remain parked");
    require(queued_status == -1,
            "cleanup-shielded queued offload run must not write canceled status");
    keel_sl_cleanup_leave();
    keel_sl_cleanup_finish();

    const int64_t susp_before_cancel = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY,
            "canceled queued offload run must complete immediately");
    require(keel_sl_global_stats().suspends == susp_before_cancel,
            "canceled queued offload run must not re-enter KEEL_SL_PARK_OFFLOAD");
    require(queued_status == (int32_t)KEEL_IO_CANCELED,
            "canceled queued offload run must write KEEL_IO_CANCELED");
    require(queued_res == 777,
            "canceled queued offload run must not overwrite result_out");
    require(keel_atomic_i64_load(&queued_runs, KEEL_MEM_ACQUIRE) == 0,
            "canceled queued offload callback must never run");

    /* 2. Explicit shielded cancel token on queued offload ignores ambient cancel,
     *    and cancels promptly when the explicit shielded token is triggered. */
    keel_cancel_state_t explicit_shielded;
    keel_cancel_init_shielded(&explicit_shielded, 0);
    keel_atomic_i64_t shielded_runs = {0};
    int64_t shielded_res = 666;
    int32_t shielded_status = -1;
    keel_coro_frame_hdr_t* shielded_frame = keel_sl_offload_run_init(
        ctx, pool, sl_offload_must_not_run_worker, &shielded_runs, &explicit_shielded,
        &shielded_res, &shielded_status);
    require(shielded_frame != NULL, "shielded offload init should return a frame");

    const int64_t sh_susp0 = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "offload with explicit shielded token must ignore ambient cancel");
    require(keel_sl_global_stats().suspends == sh_susp0 + 1,
            "offload with explicit shielded token should park");
    require(shielded_status == -1,
            "offload with explicit shielded token must not write canceled status");

    keel_cancel_trigger(&explicit_shielded);
    const int64_t sh_susp_before_explicit = keel_sl_global_stats().suspends;
    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY,
            "triggering explicit shielded token must cancel queued offload");
    require(keel_sl_global_stats().suspends == sh_susp_before_explicit,
            "explicitly canceled shielded offload must not re-park");
    require(shielded_status == (int32_t)KEEL_IO_CANCELED,
            "explicitly canceled shielded offload must write KEEL_IO_CANCELED");
    require(shielded_res == 666, "explicitly canceled shielded offload must not overwrite result");
    require(keel_atomic_i64_load(&shielded_runs, KEEL_MEM_ACQUIRE) == 0,
            "explicitly canceled queued offload callback must never run");

    /* 3. Direct frame resume + destroy_fn check on queued offload via dedicated ctx. */
    keel_task_ctx_t* direct_ctx = keel_task_ctx_create(64u * 1024u);
    require(direct_ctx != NULL, "direct offload task ctx creation failed");
    keel_atomic_i64_t direct_runs = {0};
    int64_t direct_res = 888;
    int32_t direct_status = -1;
    keel_coro_frame_hdr_t* direct_frame = keel_sl_offload_run_init(
        direct_ctx, pool, sl_offload_must_not_run_worker, &direct_runs, NULL,
        &direct_res, &direct_status);
    require(direct_frame != NULL, "direct offload run init should return a frame");
    const int64_t susp_direct = keel_sl_global_stats().suspends;
    require(direct_frame->resume_fn(direct_frame, direct_ctx) == KEEL_POLL_READY,
            "direct canceled queued offload resume must return KEEL_POLL_READY");
    require(keel_sl_global_stats().suspends == susp_direct,
            "direct canceled queued offload resume must not park");
    require(direct_status == (int32_t)KEEL_IO_CANCELED,
            "direct canceled queued offload resume must write KEEL_IO_CANCELED");
    require(direct_res == 888,
            "direct canceled queued offload resume must not overwrite result_out");
    require(direct_frame->resume_fn == NULL && direct_frame->state == 0xFFFFFFFFu &&
                (direct_frame->flags & KEEL_CORO_HDR_COMPLETED) != 0,
            "canceled offload frame must be marked completed");
    require(direct_frame->destroy_fn(direct_frame, direct_ctx) == KEEL_POLL_READY,
            "direct canceled offload frame destroy_fn must return KEEL_POLL_READY");
    keel_task_ctx_free(direct_ctx);

    /* Release the blocker job and wait for it to drain cleanly. */
    sl_gate_release(&blocker_gate);
    keel_sl_swap_ctx(blocker_ctx);
    const uint64_t blocker_deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (keel_sl_trampoline_run(blocker_ctx) != KEEL_POLL_READY) {
        require(keel_monotonic_now_ns() < blocker_deadline,
                "blocker offload job did not drain within 5s");
        sl_gate_pause_1ms(&blocker_gate);
    }
    keel_sl_swap_ctx(ctx);
    require(blocker_status == (int32_t)KEEL_IO_OK && blocker_res == 42,
            "blocker offload job should complete normally");
    keel_task_ctx_free(blocker_ctx);
    sl_gate_destroy(&blocker_gate);

    /* 4. RUNNING offload job with heap-allocated borrowed arg: ambient cancel MUST keep
     *    the frame parked until callback(arg) exits (zero UAF), then complete CANCELED. */
    sl_offload_cancel_gate_t* borrowed = (sl_offload_cancel_gate_t*)calloc(1, sizeof(*borrowed));
    require(borrowed != NULL, "borrowed offload arg alloc failed");
    sl_gate_init(borrowed);

    int64_t running_res = 999;
    int32_t running_status = -1;
    keel_coro_frame_hdr_t* running_frame = keel_sl_offload_run_init(
        ctx, pool, sl_offload_cancel_gate_worker, borrowed, NULL,
        &running_res, &running_status);
    require(running_frame != NULL, "running offload init should return a frame");
    sl_gate_wait_started(borrowed);

    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "ambient cancel on RUNNING borrowed-arg offload must stay parked until worker exits");
    require(running_status == -1,
            "RUNNING borrowed-arg offload must not write status before worker finishes");

    sl_gate_release(borrowed);
    const uint64_t borrowed_deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (keel_sl_trampoline_run(ctx) != KEEL_POLL_READY) {
        require(keel_monotonic_now_ns() < borrowed_deadline,
                "RUNNING borrowed-arg offload did not drain within 5s");
        sl_gate_pause_1ms(borrowed);
    }
    require(running_status == (int32_t)KEEL_IO_CANCELED,
            "RUNNING offload job canceled during execution must report KEEL_IO_CANCELED");
    require(running_res == 999,
            "RUNNING offload job canceled during execution must not overwrite result_out");
    require(keel_atomic_i64_load(&borrowed->runs, KEEL_MEM_ACQUIRE) == 1 &&
                keel_atomic_i64_load(&borrowed->magic_ok, KEEL_MEM_ACQUIRE) == 1,
            "worker must finish reading live borrowed arg before caller resumes");
    /* Immediately poison and free borrowed arg to verify worker no longer touches it. */
    sl_gate_destroy(borrowed);
    free(borrowed);

    /* 5. keel_sl_ffi_offload_blocking_init must stay uninterruptible under ambient cancel
     *    and always write *result_out = callback(arg). */
    sl_offload_cancel_gate_t* ffi_arg = (sl_offload_cancel_gate_t*)calloc(1, sizeof(*ffi_arg));
    require(ffi_arg != NULL, "ffi offload arg alloc failed");
    sl_gate_init(ffi_arg);

    int64_t ffi_res = -12345;
    keel_coro_frame_hdr_t* ffi_frame = keel_sl_ffi_offload_blocking_init(
        ctx, sl_offload_cancel_gate_worker, ffi_arg, &ffi_res);
    require(ffi_frame != NULL, "ffi offload init should return a frame");
    sl_gate_wait_started(ffi_arg);

    require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
            "ffi_offload_blocking must remain uninterruptible under ambient cancel");
    require(ffi_res == -12345,
            "ffi_offload_blocking must not complete prematurely under ambient cancel");

    sl_gate_release(ffi_arg);
    const uint64_t ffi_deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (keel_sl_trampoline_run(ctx) != KEEL_POLL_READY) {
        require(keel_monotonic_now_ns() < ffi_deadline,
                "ffi_offload_blocking did not drain within 5s");
        sl_gate_pause_1ms(ffi_arg);
    }
    require(ffi_res == 42,
            "ffi_offload_blocking must write worker result even under ambient cancel");
    require(keel_atomic_i64_load(&ffi_arg->runs, KEEL_MEM_ACQUIRE) == 1 &&
                keel_atomic_i64_load(&ffi_arg->magic_ok, KEEL_MEM_ACQUIRE) == 1,
            "ffi_offload_blocking worker must finish cleanly before caller frees arg");
    sl_gate_destroy(ffi_arg);
    free(ffi_arg);

    /* 6. keel_sl_tcp_connect_addr_init owns its refcounted request and honors ambient cancel
     *    immediately, writing -1 without re-parking. */
    cf->cancel_state = NULL;
    keel_task_ctx_t* conn_ctx = keel_task_ctx_create(64u * 1024u);
    require(conn_ctx != NULL, "connect task ctx creation failed");
    keel_sl_swap_ctx(conn_ctx);
    int64_t conn_fd = 123;
    keel_coro_frame_hdr_t* conn_frame = keel_sl_tcp_connect_addr_init(
        conn_ctx, "127.0.0.1", 0, &conn_fd);
    if (conn_frame != NULL) {
        keel_context_frame_t* conn_cf = keel_current_frame();
        keel_cancel_state_t* conn_prev_cancel = conn_cf->cancel_state;
        conn_cf->cancel_state = &ambient;
        const int64_t conn_susp0 = keel_sl_global_stats().suspends;
        require(keel_sl_trampoline_run(conn_ctx) == KEEL_POLL_READY,
                "canceled tcp_connect_addr must complete immediately");
        require(keel_sl_global_stats().suspends == conn_susp0,
                "canceled tcp_connect_addr must not re-park");
        require(conn_fd == -1, "canceled tcp_connect_addr must write -1");
        conn_cf->cancel_state = conn_prev_cancel;
    } else {
        require(conn_fd == -1, "immediate failed tcp_connect_addr must write -1");
    }
    keel_sl_swap_ctx(ctx);
    keel_task_ctx_free(conn_ctx);

    cf->cancel_state = prev_cancel;
    keel_sl_swap_ctx(prev_ctx);
    keel_task_ctx_free(ctx);

    keel_offload_pool_destroy(pool);
    require(keel_atomic_i64_load(&queued_runs, KEEL_MEM_ACQUIRE) == 0 &&
                keel_atomic_i64_load(&shielded_runs, KEEL_MEM_ACQUIRE) == 0 &&
                keel_atomic_i64_load(&direct_runs, KEEL_MEM_ACQUIRE) == 0,
            "canceled queued offload jobs must never execute");
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_reactor_t* reactor;
    keel_offload_pool_t* pool;
    int64_t (*offload_fn)(void*);
    void* offload_arg;
    keel_task_ctx_t** observed_ctx;
    keel_atomic_i64_t* started;
    keel_atomic_i64_t* exited;
    keel_atomic_i64_t* out_status;
    int64_t offload_res;
    int32_t tmp_status;
    bool use_offload;
} sched_park_cancel_frame_t;

static int32_t sched_park_cancel_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sched_park_cancel_frame_t* f = (sched_park_cancel_frame_t*)h;
    if (h->state == 0) {
        if (f->observed_ctx) *f->observed_ctx = ctx;
        if (f->started) keel_atomic_i64_store(f->started, 1, KEEL_MEM_RELEASE);
        keel_coro_frame_hdr_t* child = NULL;
        if (f->use_offload) {
            child = keel_sl_offload_run_init(
                ctx, f->pool, f->offload_fn, f->offload_arg, NULL,
                &f->offload_res, &f->tmp_status);
        } else {
            child = keel_sl_reactor_sleep_init(
                ctx, f->reactor, UINT64_C(10000000000), NULL, &f->tmp_status);
        }
        if (child) {
            h->state = 1;
            return KEEL_POLL_TAILCALL;
        }
    }
    if (f->out_status) keel_atomic_i64_store(f->out_status, f->tmp_status, KEEL_MEM_RELEASE);
    if (f->exited) keel_atomic_i64_fetch_add(f->exited, 1, KEEL_MEM_RELEASE);
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sched_park_cancel_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sched_park_cancel_frame_t* f = (sched_park_cancel_frame_t*)h;
    if (f->exited && (h->flags & KEEL_CORO_HDR_COMPLETED) == 0) {
        keel_atomic_i64_fetch_add(f->exited, 1, KEEL_MEM_RELEASE);
    }
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    keel_reactor_t* reactor;
    keel_offload_pool_t* pool;
    int64_t (*offload_fn)(void*);
    void* offload_arg;
    keel_task_ctx_t** observed_ctx;
    keel_atomic_i64_t* started;
    keel_atomic_i64_t* exited;
    keel_atomic_i64_t* out_status;
    bool use_offload;
} sched_park_cancel_arg_t;

static keel_coro_frame_hdr_t* sched_park_cancel_init(keel_task_ctx_t* ctx, void* arg_ptr, void* out_ptr) {
    (void)out_ptr;
    sched_park_cancel_arg_t* arg = (sched_park_cancel_arg_t*)arg_ptr;
    uint32_t flags = 0;
    sched_park_cancel_frame_t* f = (sched_park_cancel_frame_t*)keel_task_frame_alloc(
        ctx, sizeof(*f), &flags);
    require(f != NULL, "sched_park_cancel_frame_t alloc failed");
    memset(f, 0, sizeof(*f));
    f->reactor = arg->reactor;
    f->pool = arg->pool;
    f->offload_fn = arg->offload_fn;
    f->offload_arg = arg->offload_arg;
    f->observed_ctx = arg->observed_ctx;
    f->started = arg->started;
    f->exited = arg->exited;
    f->out_status = arg->out_status;
    f->tmp_status = -1;
    f->use_offload = arg->use_offload;
    keel_coro_frame_link(ctx, &f->hdr, sched_park_cancel_resume, sched_park_cancel_destroy,
                         "test.sched_park_cancel", sizeof(*f), flags);
    return &f->hdr;
}

static void test_scheduled_reactor_and_offload_ambient_cancel_unlink(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int64_t mgr = keel_vthread_isolated_create(1, 64);
    require(mgr != 0, "vthread manager create failed");
    int64_t scope = keel_vthread_scope_create(mgr, 0);
    require(scope != 0, "vthread scope create failed");
    int64_t scope_running = keel_vthread_scope_create(mgr, 0);
    require(scope_running != 0, "vthread running scope create failed");

    keel_sl_sched_t* sched = keel_sl_sched_create_local(8);
    require(sched != NULL, "local scheduler create failed");
    keel_reactor_t* reactor = keel_reactor_create();
    require(reactor != NULL, "reactor create failed");
    keel_offload_pool_t* pool = keel_offload_pool_create(1, 4);
    require(pool != NULL, "offload pool create failed");

    sl_offload_cancel_gate_t running_gate;
    sl_gate_init(&running_gate);
    keel_atomic_i64_t queued_runs = {0};

    keel_task_ctx_t* reactor_ctx = NULL;
    keel_atomic_i64_t reactor_started = {0};
    keel_atomic_i64_t reactor_exited = {0};
    keel_atomic_i64_t reactor_status = {0};
    sched_park_cancel_arg_t reactor_arg = {
        .reactor = reactor,
        .observed_ctx = &reactor_ctx,
        .started = &reactor_started,
        .exited = &reactor_exited,
        .out_status = &reactor_status,
        .use_offload = false,
    };

    keel_task_ctx_t* running_ctx = NULL;
    keel_atomic_i64_t running_started = {0};
    keel_atomic_i64_t running_exited = {0};
    keel_atomic_i64_t running_status = {0};
    sched_park_cancel_arg_t running_arg = {
        .pool = pool,
        .offload_fn = sl_offload_cancel_gate_worker,
        .offload_arg = &running_gate,
        .observed_ctx = &running_ctx,
        .started = &running_started,
        .exited = &running_exited,
        .out_status = &running_status,
        .use_offload = true,
    };

    keel_task_ctx_t* queued_ctx = NULL;
    keel_atomic_i64_t queued_started = {0};
    keel_atomic_i64_t queued_exited = {0};
    keel_atomic_i64_t queued_status = {0};
    sched_park_cancel_arg_t queued_arg = {
        .pool = pool,
        .offload_fn = sl_offload_must_not_run_worker,
        .offload_arg = &queued_runs,
        .observed_ctx = &queued_ctx,
        .started = &queued_started,
        .exited = &queued_exited,
        .out_status = &queued_status,
        .use_offload = true,
    };

    int32_t out_a = 0, out_b = 0, out_c = 0;
    require(kova_vscope_spawn_stackless_sched(scope, sched, sched_park_cancel_init, &reactor_arg, &out_a) ==
                KEEL_SPAWN_OK,
            "spawn scheduled reactor cancel task failed");
    require(kova_vscope_spawn_stackless_sched(scope_running, sched, sched_park_cancel_init, &running_arg, &out_b) ==
                KEEL_SPAWN_OK,
            "spawn scheduled running offload task failed");

    /* Step until reactor task parks and running offload task occupies the single worker. */
    while (kova_sl_local_step(sched) != 0) {}
    sl_gate_wait_started(&running_gate);

    /* Now spawn the queued offload task so it is deterministically QUEUED behind running_gate. */
    require(kova_vscope_spawn_stackless_sched(scope, sched, sched_park_cancel_init, &queued_arg, &out_c) ==
                KEEL_SPAWN_OK,
            "spawn scheduled queued offload task failed");
    while (kova_sl_local_step(sched) != 0) {}

    require(keel_atomic_i64_load(&reactor_started, KEEL_MEM_ACQUIRE) == 1 && reactor_ctx != NULL,
            "reactor task did not park");
    require(keel_atomic_i64_load(&running_started, KEEL_MEM_ACQUIRE) == 1 && running_ctx != NULL,
            "running offload task did not park");
    require(keel_atomic_i64_load(&queued_started, KEEL_MEM_ACQUIRE) == 1 && queued_ctx != NULL,
            "queued offload task did not park");
    require(keel_atomic_i64_load(&reactor_exited, KEEL_MEM_ACQUIRE) == 0 &&
                keel_atomic_i64_load(&running_exited, KEEL_MEM_ACQUIRE) == 0 &&
                keel_atomic_i64_load(&queued_exited, KEEL_MEM_ACQUIRE) == 0,
            "tasks should remain parked before ambient cancel");

    /* Trigger ambient scope cancel and wake reactor + queued offload: both must finish
     * immediately without re-parking. */
    keel_vthread_scope_cancel(scope);
    const int64_t susp_before_wake = keel_sl_global_stats().suspends;
    extern void* kova_sl_ctx_sched_task(keel_task_ctx_t* ctx);
    extern int32_t kova_sl_wait_wake_cancel(void* task);
    kova_sl_wait_wake_cancel(kova_sl_ctx_sched_task(reactor_ctx));
    kova_sl_wait_wake_cancel(kova_sl_ctx_sched_task(queued_ctx));
    while (kova_sl_local_step(sched) != 0) {}

    require(keel_sl_global_stats().suspends == susp_before_wake,
            "canceled scheduled reactor and queued offload tasks must not re-park");
    require(keel_atomic_i64_load(&reactor_exited, KEEL_MEM_ACQUIRE) == 1,
            "scheduled reactor task did not complete on ambient cancel");
    require(keel_atomic_i64_load(&queued_exited, KEEL_MEM_ACQUIRE) == 1,
            "scheduled queued offload task did not complete on ambient cancel");
    require(keel_atomic_i64_load(&reactor_status, KEEL_MEM_ACQUIRE) == KEEL_IO_CANCELED,
            "scheduled reactor task must report KEEL_IO_CANCELED");
    require(keel_atomic_i64_load(&queued_status, KEEL_MEM_ACQUIRE) == KEEL_IO_CANCELED,
            "scheduled queued offload task must report KEEL_IO_CANCELED");
    require(keel_atomic_i64_load(&queued_runs, KEEL_MEM_ACQUIRE) == 0,
            "canceled scheduled queued offload callback must never run");

    /* Canceling and waking the RUNNING offload task while worker is still inside callback(arg)
     * must keep it parked until the worker exits. */
    keel_vthread_scope_cancel(scope_running);
    extern void* kova_sl_ctx_sched_task(keel_task_ctx_t* ctx);
    extern int32_t kova_sl_wait_wake_cancel(void* task);
    kova_sl_wait_wake_cancel(kova_sl_ctx_sched_task(running_ctx));
    while (kova_sl_local_step(sched) != 0) {}
    require(keel_atomic_i64_load(&running_exited, KEEL_MEM_ACQUIRE) == 0,
            "RUNNING scheduled offload task must wait for worker before completing");

    sl_gate_release(&running_gate);
    const uint64_t running_deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (keel_atomic_i64_load(&running_exited, KEEL_MEM_ACQUIRE) == 0) {
        require(keel_monotonic_now_ns() < running_deadline,
                "RUNNING scheduled offload task did not drain within 5s");
        if (kova_sl_local_step(sched) == 0) {
            sl_gate_pause_1ms(&running_gate);
        }
    }
    require(keel_atomic_i64_load(&running_status, KEEL_MEM_ACQUIRE) == KEEL_IO_CANCELED,
            "RUNNING scheduled offload task must report KEEL_IO_CANCELED after draining");
    require(keel_atomic_i64_load(&running_gate.runs, KEEL_MEM_ACQUIRE) == 1 &&
                keel_atomic_i64_load(&running_gate.magic_ok, KEEL_MEM_ACQUIRE) == 1,
            "RUNNING scheduled offload worker must observe live borrowed arg");

    (void)keel_vthread_scope_join(scope);
    (void)keel_vthread_scope_join(scope_running);
    keel_sl_sched_destroy(sched);
    keel_vthread_scope_destroy(scope);
    keel_vthread_scope_destroy(scope_running);
    require(keel_vthread_destroy_checked(mgr) == 0, "vthread destroy failed");

    keel_offload_pool_destroy(pool);
    keel_reactor_destroy(reactor);
    sl_gate_destroy(&running_gate);

    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "scheduled reactor/offload cancel leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "scheduled reactor/offload cancel leaked frame slab bytes");
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_mpmc_chan_t* ch1;
    keel_mpmc_chan_t* ch2;
    bool is_send;
    bool destroy_ch1_on_resume;
    bool rearm_ch2_on_resume;
    int64_t send_value;
    int64_t received1;
    int64_t received2;
    keel_atomic_i64_t* started;
    keel_atomic_i64_t* peer_done;
    keel_atomic_i64_t* out_status;
    keel_atomic_i64_t* out_received;
    keel_atomic_i64_t* exited;
} chan_arm_cancel_frame_t;

typedef struct {
    keel_mpmc_chan_t* ch1;
    keel_mpmc_chan_t* ch2;
    bool is_send;
    bool destroy_ch1_on_resume;
    bool rearm_ch2_on_resume;
    int64_t send_value;
    keel_atomic_i64_t* started;
    keel_atomic_i64_t* peer_done;
    keel_atomic_i64_t* out_status;
    keel_atomic_i64_t* out_received;
    keel_atomic_i64_t* exited;
} chan_arm_cancel_arg_t;

static int32_t chan_arm_cancel_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    chan_arm_cancel_frame_t* f = (chan_arm_cancel_frame_t*)h;
    if (h->state == 0) {
        if (f->started) keel_atomic_i64_store(f->started, 1, KEEL_MEM_RELEASE);
        int32_t rc = f->is_send
            ? keel_sl_chan_send_arm((intptr_t)f->ch1, f->send_value)
            : keel_sl_chan_recv_arm((intptr_t)f->ch1, (intptr_t)&f->received1);
        if (rc == KEEL_SL_PENDING) {
            h->state = 1;
            return KEEL_POLL_PENDING;
        }
        int64_t st = keel_sl_last_status();
        if (f->out_status) keel_atomic_i64_store(f->out_status, st, KEEL_MEM_RELEASE);
        if (f->out_received) keel_atomic_i64_store(f->out_received, f->received1, KEEL_MEM_RELEASE);
        if (f->rearm_ch2_on_resume && f->ch2 != NULL) {
            int32_t rc2 = keel_sl_chan_recv_arm((intptr_t)f->ch2, (intptr_t)&f->received2);
            if (rc2 == KEEL_SL_PENDING) {
                h->state = 2;
                return KEEL_POLL_PENDING;
            }
        }
        if (f->destroy_ch1_on_resume && f->ch1 != NULL) {
            if (f->peer_done) {
                while (keel_atomic_i64_load(f->peer_done, KEEL_MEM_ACQUIRE) == 0) {
                    /* wait for peer send to exit channel lock before destroying */
                }
            }
            keel_mpmc_chan_close(f->ch1);
            keel_mpmc_chan_destroy(f->ch1);
            f->ch1 = NULL;
        }
        if (f->exited) keel_atomic_i64_fetch_add(f->exited, 1, KEEL_MEM_RELEASE);
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    if (h->state == 1) {
        int64_t st = keel_sl_last_status();
        if (f->out_status) keel_atomic_i64_store(f->out_status, st, KEEL_MEM_RELEASE);
        if (f->out_received) keel_atomic_i64_store(f->out_received, f->received1, KEEL_MEM_RELEASE);
        if (f->destroy_ch1_on_resume && f->ch1 != NULL) {
            if (f->peer_done) {
                while (keel_atomic_i64_load(f->peer_done, KEEL_MEM_ACQUIRE) == 0) {
                    /* wait for peer send to exit channel lock before destroying */
                }
            }
            keel_mpmc_chan_close(f->ch1);
            keel_mpmc_chan_destroy(f->ch1);
            f->ch1 = NULL;
        }
        if (f->rearm_ch2_on_resume && f->ch2 != NULL) {
            int32_t rc2 = keel_sl_chan_recv_arm((intptr_t)f->ch2, (intptr_t)&f->received2);
            if (rc2 == KEEL_SL_PENDING) {
                h->state = 2;
                return KEEL_POLL_PENDING;
            }
        }
        if (f->exited) keel_atomic_i64_fetch_add(f->exited, 1, KEEL_MEM_RELEASE);
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    if (f->exited) keel_atomic_i64_fetch_add(f->exited, 1, KEEL_MEM_RELEASE);
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t chan_arm_cancel_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    chan_arm_cancel_frame_t* f = (chan_arm_cancel_frame_t*)h;
    if (f->destroy_ch1_on_resume && f->ch1 != NULL) {
        if (f->peer_done) {
            while (keel_atomic_i64_load(f->peer_done, KEEL_MEM_ACQUIRE) == 0) {}
        }
        keel_mpmc_chan_close(f->ch1);
        keel_mpmc_chan_destroy(f->ch1);
        f->ch1 = NULL;
    }
    if (f->exited && (h->flags & KEEL_CORO_HDR_COMPLETED) == 0) {
        keel_atomic_i64_fetch_add(f->exited, 1, KEEL_MEM_RELEASE);
    }
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* chan_arm_cancel_init(keel_task_ctx_t* ctx, void* arg_ptr, void* out_ptr) {
    (void)out_ptr;
    chan_arm_cancel_arg_t* arg = (chan_arm_cancel_arg_t*)arg_ptr;
    uint32_t flags = 0;
    chan_arm_cancel_frame_t* f = (chan_arm_cancel_frame_t*)keel_task_frame_alloc(
        ctx, sizeof(*f), &flags);
    require(f != NULL, "chan_arm_cancel_frame_t alloc failed");
    memset(f, 0, sizeof(*f));
    f->ch1 = arg->ch1;
    f->ch2 = arg->ch2;
    f->is_send = arg->is_send;
    f->destroy_ch1_on_resume = arg->destroy_ch1_on_resume;
    f->rearm_ch2_on_resume = arg->rearm_ch2_on_resume;
    f->send_value = arg->send_value;
    f->started = arg->started;
    f->peer_done = arg->peer_done;
    f->out_status = arg->out_status;
    f->out_received = arg->out_received;
    f->exited = arg->exited;
    keel_coro_frame_link(ctx, &f->hdr, chan_arm_cancel_resume, chan_arm_cancel_destroy,
                         "test.chan_arm_cancel", sizeof(*f), flags);
    return &f->hdr;
}

static void test_channel_arm_cancel_toctou_and_peer_race(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int64_t mgr = keel_vthread_isolated_create(2, 128);
    require(mgr != 0, "toctou manager create failed");

    /* Sub-case A: Empty recv and full send concurrently canceled must never hang. */
    for (int iter = 0; iter < 128; ++iter) {
        const bool is_send = (iter & 1) != 0;
        keel_mpmc_chan_t* ch = keel_mpmc_chan_create(is_send ? 1 : 0);
        require(ch != NULL, "toctou channel create failed");
        if (is_send) {
            keel_wait_status_t st = 0;
            require(keel_mpmc_chan_try_send_status(ch, 999, &st) && st == KEEL_WAIT_OK,
                    "prefill capacity-1 channel for full send_arm cancel test");
        }
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        require(scope != 0, "toctou scope create failed");
        keel_atomic_i64_t started = {0};
        keel_atomic_i64_t exited = {0};
        keel_atomic_i64_t out_status = {0};
        chan_arm_cancel_arg_t arg = {
            .ch1 = ch,
            .is_send = is_send,
            .send_value = 42,
            .started = &started,
            .out_status = &out_status,
            .exited = &exited,
        };
        int32_t out = 0;
        require(keel_vscope_spawn_stackless(scope, chan_arm_cancel_init, &arg, &out) == KEEL_SPAWN_OK,
                "toctou child spawn failed");

        /* Vary cancel timing across the sl_channel_arm TOCTOU window. */
        if ((iter % 3) == 1) {
            while (keel_atomic_i64_load(&started, KEEL_MEM_ACQUIRE) == 0) {}
        } else if ((iter % 3) == 2) {
            while (keel_atomic_i64_load(&started, KEEL_MEM_ACQUIRE) == 0) {}
            for (volatile int spin = 0; spin < (iter & 63) * 8; ++spin) {}
        }
        keel_vthread_scope_cancel(scope);

        const uint64_t t0 = keel_monotonic_now_ns();
        (void)keel_vthread_scope_join(scope);
        require(keel_monotonic_now_ns() - t0 < UINT64_C(2000000000),
                "sl_channel_arm concurrent cancel hung permanently (TOCTOU regression)");
        require(keel_atomic_i64_load(&exited, KEEL_MEM_ACQUIRE) == 1,
                "canceled channel_arm child must exit exactly once");

        keel_vthread_scope_destroy(scope);
        keel_mpmc_chan_close(ch);
        keel_mpmc_chan_destroy(ch);
    }

    /* Sub-case B: Concurrent cancel vs peer send must never silently drop a delivered value. */
    for (int iter = 0; iter < 128; ++iter) {
        keel_mpmc_chan_t* ch = keel_mpmc_chan_create(0);
        require(ch != NULL, "peer race channel create failed");
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        require(scope != 0, "peer race scope create failed");
        keel_atomic_i64_t started = {0};
        keel_atomic_i64_t exited = {0};
        keel_atomic_i64_t out_status = {0};
        keel_atomic_i64_t out_received = {0};
        const int64_t expected = INT64_C(0x5A0000) + iter;
        chan_arm_cancel_arg_t arg = {
            .ch1 = ch,
            .is_send = false,
            .started = &started,
            .out_status = &out_status,
            .out_received = &out_received,
            .exited = &exited,
        };
        int32_t out = 0;
        require(keel_vscope_spawn_stackless(scope, chan_arm_cancel_init, &arg, &out) == KEEL_SPAWN_OK,
                "peer race child spawn failed");

        while (keel_atomic_i64_load(&started, KEEL_MEM_ACQUIRE) == 0) {}
        keel_wait_status_t send_status = 0;
        bool sent = false;
        if ((iter & 1) == 0) {
            sent = keel_mpmc_chan_try_send_status(ch, expected, &send_status);
            keel_vthread_scope_cancel(scope);
        } else {
            keel_vthread_scope_cancel(scope);
            sent = keel_mpmc_chan_try_send_status(ch, expected, &send_status);
        }

        const uint64_t t0 = keel_monotonic_now_ns();
        (void)keel_vthread_scope_join(scope);
        require(keel_monotonic_now_ns() - t0 < UINT64_C(2000000000),
                "peer race cancel+send hung in scope join");
        require(keel_atomic_i64_load(&exited, KEEL_MEM_ACQUIRE) == 1,
                "peer race child must exit once");

        if (sent && send_status == KEEL_WAIT_OK) {
            require(keel_atomic_i64_load(&out_status, KEEL_MEM_ACQUIRE) == KEEL_WAIT_OK &&
                        keel_atomic_i64_load(&out_received, KEEL_MEM_ACQUIRE) == expected,
                    "successful peer send must be observed by receiver without message loss");
        }

        keel_vthread_scope_destroy(scope);
        keel_mpmc_chan_close(ch);
        keel_mpmc_chan_destroy(ch);
    }

    require(keel_vthread_destroy_checked(mgr) == 0, "toctou manager destroy failed");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "channel_arm cancel TOCTOU test leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "channel_arm cancel TOCTOU test leaked frame slab bytes");
}

#if !defined(_WIN32)
typedef struct {
    keel_mpmc_chan_t* ch1;
    keel_mpmc_chan_t* ch2;
    keel_atomic_i64_t* started;
    keel_atomic_i64_t* peer_done;
    int64_t payload;
} inflight_peer_arg_t;

static void* inflight_peer_sender(void* raw) {
    inflight_peer_arg_t* arg = (inflight_peer_arg_t*)raw;
    while (keel_atomic_i64_load(arg->started, KEEL_MEM_ACQUIRE) == 0) {
        sched_yield();
    }
    for (int tries = 0; tries < 64; ++tries) {
        keel_wait_status_t st = 0;
        if (keel_mpmc_chan_try_send_status(arg->ch1, arg->payload, &st)) {
            break;
        }
        sched_yield();
    }
    if (arg->ch2 != NULL) {
        keel_wait_status_t st2 = 0;
        (void)keel_mpmc_chan_try_send_status(arg->ch2, arg->payload + 1, &st2);
    }
    keel_atomic_i64_store(arg->peer_done, 1, KEEL_MEM_RELEASE);
    return NULL;
}

static void test_channel_cancel_inflight_barrier_stress(void) {
    const keel_sl_stats_t before = keel_sl_global_stats();
    int64_t mgr = keel_vthread_isolated_create(2, 128);
    require(mgr != 0, "inflight barrier manager create failed");

    for (int iter = 0; iter < 128; ++iter) {
        const bool destroy_on_resume = (iter & 1) == 0;
        keel_mpmc_chan_t* ch1 = keel_mpmc_chan_create(0);
        keel_mpmc_chan_t* ch2 = destroy_on_resume ? NULL : keel_mpmc_chan_create(1);
        require(ch1 != NULL && (destroy_on_resume || ch2 != NULL),
                "inflight barrier channel create failed");

        int64_t scope = keel_vthread_scope_create(mgr, 0);
        require(scope != 0, "inflight barrier scope create failed");
        keel_atomic_i64_t started = {0};
        keel_atomic_i64_t peer_done = {0};
        keel_atomic_i64_t exited = {0};

        inflight_peer_arg_t peer_arg = {
            .ch1 = ch1,
            .ch2 = ch2,
            .started = &started,
            .peer_done = &peer_done,
            .payload = INT64_C(0x770000) + iter,
        };
        pthread_t peer_thread;
        require(pthread_create(&peer_thread, NULL, inflight_peer_sender, &peer_arg) == 0,
                "start inflight peer sender thread");

        chan_arm_cancel_arg_t child_arg = {
            .ch1 = ch1,
            .ch2 = ch2,
            .is_send = false,
            .destroy_ch1_on_resume = destroy_on_resume,
            .rearm_ch2_on_resume = !destroy_on_resume,
            .started = &started,
            .peer_done = &peer_done,
            .exited = &exited,
        };
        int32_t out = 0;
        require(keel_vscope_spawn_stackless(scope, chan_arm_cancel_init, &child_arg, &out) == KEEL_SPAWN_OK,
                "inflight barrier child spawn failed");

        while (keel_atomic_i64_load(&started, KEEL_MEM_ACQUIRE) == 0) {
            sched_yield();
        }
        /* Race scope cancel (SL_CANCEL_WAKE_STATUS -> cancel_recv) against peer wake +
         * immediate channel destruction (even iters) or consecutive rearm/completion (odd iters). */
        keel_vthread_scope_cancel(scope);

        require(pthread_join(peer_thread, NULL) == 0, "join inflight peer sender thread");
        const uint64_t t0 = keel_monotonic_now_ns();
        (void)keel_vthread_scope_join(scope);
        require(keel_monotonic_now_ns() - t0 < UINT64_C(2000000000),
                "inflight barrier stress hung in scope join");
        require(keel_atomic_i64_load(&exited, KEEL_MEM_ACQUIRE) == 1,
                "inflight barrier child must exit once");

        keel_vthread_scope_destroy(scope);
        if (!destroy_on_resume) {
            keel_mpmc_chan_close(ch1);
            keel_mpmc_chan_destroy(ch1);
        }
        if (ch2 != NULL) {
            keel_mpmc_chan_close(ch2);
            keel_mpmc_chan_destroy(ch2);
        }
    }

    require(keel_vthread_destroy_checked(mgr) == 0, "inflight barrier manager destroy failed");
    const keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "inflight barrier stress leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live,
            "inflight barrier stress leaked frame slab bytes");
}
#endif

int main(int argc, char** argv) {
    test_slab_bump_growth_and_free();
    test_slab_budget_overflow_is_fatal();
#if !defined(_WIN32)
    test_pending_cleanup_rejects_raw_destroy();
#endif
    test_async_backtrace_chain();
    test_unbuffered_channel_ping_pong();
    test_buffered_close_drains_and_wakes();
    test_scheduler_destroy_releases_parked_task();
    test_scheduler_destroy_drains_ready_and_timer_tasks();
    test_scheduler_destroy_drains_reactor_sleep_immediately();
    test_reactor_sleep_manual_release_single_owner();
    test_reactor_sleep_multiple_slots_same_task();
    test_scheduler_destroy_cancels_channel_wait();
    test_m23_wait_deadline_shutdown_local();
    test_m23_wait_deadline_shutdown_multiworker();
    test_m23_wait_deadline_local_step();
    test_stackless_task_local_snapshot();
    test_stackless_cancel_snapshot();
    test_negative_sleep_status();
    test_manager_destroy_drains_native_tasks();
    test_scheduler_sleep_boundaries();
    test_reactor_sleep_results();
    test_ten_thousand_sleeping_tasks();
#if !defined(_WIN32)
    test_local_stackless_owner();
    test_local_mixed_pump();
    test_local_mixed_join();
    test_scheduler_destroy_waits_for_claimed_channel_wake();
    test_consecutive_await_drains_claimed_wake();
    test_manager_destroy_races_first_stackless_spawn();
    test_manager_concurrent_first_stackless_spawn();
    test_manager_stackless_spawn_races_close_join_cleanup_destroy();
    test_manager_independent_concurrent_init_and_spawn();
    test_local_manager_foreign_stackless_spawn_and_owner_drain();
    test_manager_stackless_admission_status_contracts();
    test_reactor_sleep_concurrent_cancel();
    test_reactor_timer_callback_cancels_token();
#endif
#if !defined(_WIN32)
    if (argc >= 3) {
        if (compiler_supports_taskmgr(argv[1])) {
            test_end_to_end_parity(argv[1], argv[2]);
            test_erased_capture_rejected(argv[1]);
            test_conservative_fallback(argv[1]);
            test_nested_child_cleanup_ir(argv[1]);
        } else {
            fprintf(stderr, "stackless e2e checks skipped: compiler lacks std.task.TaskMgr\n");
        }
    } else {
        fprintf(stderr, "stackless e2e parity skipped: expected <kova> <fixture>\n");
    }
#else
    (void)argc;
    (void)argv;
#endif
    test_scope_child_long_sleep_fail_fast_cancel();
    test_scope_join_external_destroy_cancels_and_drains();
    test_scope_join_shared_sched_unstarted_child_destroy();
    test_scope_cancel_concurrent_with_child_init();
#if !defined(_WIN32)
    test_pinned_task_woken_into_scheduler_destroy();
    test_mixed_pinned_and_unpinned_multiworker_and_parked_shutdown();
#endif
    test_udp_recv_bytes_stackless_suspend_and_empty();
    test_reactor_ambient_cancel_no_repark();
    test_offload_ambient_cancel_no_repark();
    test_scheduled_reactor_and_offload_ambient_cancel_unlink();
    test_channel_arm_cancel_toctou_and_peer_race();
#if !defined(_WIN32)
    test_channel_cancel_inflight_barrier_stress();
#endif
    puts("stackless coroutine tests passed");
    return 0;
}
