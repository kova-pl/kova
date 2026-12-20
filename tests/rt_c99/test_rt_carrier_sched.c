/*
 * Assertion map for tests/test_rt_carrier_sched.cpp
 * Each entry in main names the corresponding C++ test. Match CHECK to
 * require by callback and predicate order. Named functions replace lambdas.
 * SPAWN, IDLE and DRAINED_DESTROY cover admission, deadlines and final stats.
 * arm_waker and create_ws include their respective non-null checks.
 * ACQUIRE maps to the timed semaphore take, WAIT_UNTIL to eventually, and
 * PUMP_UNTIL to pump_until. ReclaimRace uses a two-way semaphore barrier.
 * test_wait_arbitration retains the sequentially consistent winner count
 * and checks the winning arm and result after both contenders join.
 * freeze_task covers freeze_task, frozen_sibling_task and local_freeze_task.
 * Each keeps its own canary and the WS scale case also checks the stack alias.
 *
 * From the repository root with the native runtime built:
 *   clang -std=c99 -pedantic-errors -Wall -Wextra -Werror -O3 -fexceptions \
 *      -I include tests/rt_c99/test_rt_carrier_sched.c \
 *      build/macos-arm64-release/libkeel_rt.a -pthread -o /tmp/carrier-sched-c99
 *   /tmp/carrier-sched-c99
 * With MSVC, use /std:c11 /experimental:c11atomics as in the runtime build.
 */
#if !defined(_WIN32)
#if !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__linux__) && !defined(_DEFAULT_SOURCE)
#define _DEFAULT_SOURCE
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif
#endif

/* The pinned runtime headers use C11 declarations. Keep the exceptions to
 * C99 diagnostics scoped to those headers while preserving their ABI. */
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "keel/runtime/rt_sync.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_test.h"
#include "keel/runtime/rt_stackless.h"
#include "keel/runtime/rt_types.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif
#include <fenv.h>
#include <stdbool.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if !defined(_WIN32)
#include <errno.h>
#include <signal.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#endif

#define ARRAY_COUNT(array) (sizeof(array) / sizeof((array)[0]))

/* Preserve the C++ test's memory orders on both compiler paths. */
#if defined(_MSC_VER) && !defined(__clang__)
#define TEST_ATOMIC(type) _Atomic(type)
#define TEST_ORDER_ACQUIRE memory_order_acquire
#define TEST_ORDER_RELEASE memory_order_release
#define TEST_ORDER_RELAXED memory_order_relaxed
#define TEST_ORDER_SEQ_CST memory_order_seq_cst
#define LOAD(value, order) atomic_load_explicit(&(value), TEST_ORDER_##order)
#define STORE(ptr, next, order) atomic_store_explicit((ptr), (next), TEST_ORDER_##order)
#define INCREMENT(ptr, order) atomic_fetch_add_explicit((ptr), 1, TEST_ORDER_##order)
#else
#define TEST_ATOMIC(type) type
#define LOAD(value, order) __atomic_load_n(&(value), __ATOMIC_##order)
#define STORE(ptr, next, order) __atomic_store_n((ptr), (next), __ATOMIC_##order)
#define INCREMENT(ptr, order) __atomic_fetch_add((ptr), 1, __ATOMIC_##order)
#endif
static const uint64_t second_ns = UINT64_C(1000000000);
static const bool freeze_supported = KEEL_CORO_FREEZE_SUPPORTED;
#define SPAWNED(kind, sched, fn, arg) (keel_##kind##_sched_spawn((sched), (fn), (arg)) == KEEL_SPAWN_OK)
#define SPAWN(kind, sched, fn, arg) CHECK(SPAWNED(kind, sched, fn, arg))
#define IDLE(kind, sched, seconds) keel_##kind##_sched_wait_idle((sched), after_seconds(seconds))
#define SEND(channel, value, deadline) keel_mpmc_chan_send_wait((channel), (value), NULL, (deadline))
#define RECV(channel, value, deadline) keel_mpmc_chan_recv_wait((channel), (value), NULL, (deadline))
#define PARKED(waker) (keel_carrier_waker_phase(waker) == KEEL_CARRIER_PARKED)
#define COMPLETED(gate) (keel_completion_wait((gate), NULL, 0) == KEEL_WAIT_OK)
static uint64_t after_seconds(unsigned seconds) { return keel_monotonic_now_ns() + seconds * second_ns; }
static uint64_t after_ms(unsigned milliseconds) { return keel_monotonic_now_ns() + milliseconds * UINT64_C(1000000); }
static void fail_check(const char* expression, int line) {
    fprintf(stderr, "%s:%d: %s\n", __FILE__, line, expression); abort();
}

#define CHECK(condition) do { if (!(condition)) fail_check(#condition, __LINE__); } while (0)
typedef struct { keel_os_mutex_t mutex; keel_os_cond_t cond; bool available; } test_semaphore_t;
static void semaphore_init(test_semaphore_t* semaphore) {
    CHECK(keel_os_mutex_init(&semaphore->mutex)); CHECK(keel_os_cond_init(&semaphore->cond)); semaphore->available = false;
}
static void semaphore_destroy(test_semaphore_t* semaphore) {
    keel_os_cond_destroy(&semaphore->cond); keel_os_mutex_destroy(&semaphore->mutex);
}
static void semaphore_release(test_semaphore_t* semaphore) {
    keel_os_mutex_lock(&semaphore->mutex);
    semaphore->available = true; keel_os_cond_signal(&semaphore->cond);
    keel_os_mutex_unlock(&semaphore->mutex);
}
static bool semaphore_take(test_semaphore_t* semaphore, uint64_t timeout_ns) {
    uint64_t deadline = timeout_ns ? keel_monotonic_now_ns() + timeout_ns : 0; keel_os_mutex_lock(&semaphore->mutex);
    while (!semaphore->available && keel_os_cond_wait(&semaphore->cond, &semaphore->mutex, deadline)) continue;
    bool acquired = semaphore->available;
    if (acquired) semaphore->available = false;
    keel_os_mutex_unlock(&semaphore->mutex);
    return acquired;
}

#define ACQUIRE(semaphore) CHECK(semaphore_take(semaphore, 10 * second_ns))
static keel_os_thread_t start_thread(keel_os_thread_fn_t fn, void* arg) {
    keel_os_thread_t thread; CHECK(keel_os_thread_start(&thread, fn, arg)); return thread;
}
static void sleep_ms(unsigned milliseconds) {
#if defined(_WIN32)
    Sleep(milliseconds);
#else
    struct timespec remaining = {(time_t)(milliseconds / 1000), (long)(milliseconds % 1000) * 1000000L};
    while (nanosleep(&remaining, &remaining) != 0) CHECK(errno == EINTR);
#endif
}

#define POLL_UNTIL(end, condition, poll) \
    do { \
        uint64_t poll_deadline = (end); \
        while (!(condition)) { \
            if (keel_monotonic_now_ns() >= poll_deadline) fail_check(#condition, __LINE__); \
            poll; \
        } \
    } while (0)

#define WAIT_FOR(timeout, condition) \
    POLL_UNTIL(keel_monotonic_now_ns() + (timeout), condition, keel_wait_spin_yield())
#define WAIT_UNTIL(condition) WAIT_FOR(10 * second_ns, condition)
#define PUMP_UNTIL(local, condition) \
    POLL_UNTIL(after_seconds(10), condition, (void)keel_local_sched_wait_idle((local), after_ms(5)))
static void clear_switch_observer(void) { keel_carrier_set_switch_observer(NULL, NULL); }
static keel_carrier_waker_t arm_waker(void) {
    keel_carrier_waker_t waker = keel_coro_arm_waker(); CHECK(waker.target); return waker;
}
static void drop_waker(keel_carrier_waker_t waker) {
    keel_coro_disarm_waker(waker); keel_waker_release(waker);
}
typedef struct { keel_carrier_waker_t stale, current; test_semaphore_t attempted; } raw_notify_t;
static void raw_notify(void* arg) { raw_notify_t* notify = arg;
    keel_waker_wake(notify->stale); semaphore_release(&notify->attempted);
    WAIT_FOR(2 * second_ns, PARKED(notify->current));
    keel_waker_wake(notify->current); keel_waker_wake(notify->current);
}

static keel_ws_sched_t* create_ws(size_t workers, size_t capacity) {
    keel_ws_sched_t* ws = keel_ws_sched_create(workers, capacity); CHECK(ws != NULL); return ws;
}

static void test_raw_carrier_smoke(void) {
    keel_context_frame_t* root = keel_current_frame(); CHECK(!keel_current_carrier().hooks->is_coro);
    keel_carrier_waker_t stale = arm_waker(); keel_waker_wake(stale);
    CHECK(keel_coro_park_with_waker(stale, 0)); keel_coro_disarm_waker(stale); keel_carrier_waker_t current = arm_waker();
    raw_notify_t notify = {.stale = stale, .current = current}; semaphore_init(&notify.attempted); keel_os_thread_t notifier = start_thread(raw_notify, &notify);
    CHECK(semaphore_take(&notify.attempted, 2 * second_ns)); CHECK(keel_coro_park_with_waker(current, after_seconds(2))); CHECK(keel_current_frame() == root);
    keel_os_thread_join(notifier); semaphore_destroy(&notify.attempted); drop_waker(current); keel_waker_release(stale);
    keel_wait_op_t wait; CHECK(keel_wait_op_init(&wait)); CHECK(keel_wait_op_park(&wait, after_ms(1)) == KEEL_WAIT_TIMED_OUT); keel_wait_op_destroy(&wait);
}
typedef struct { keel_wait_op_t* op; TEST_ATOMIC(unsigned)* winners; size_t index; } wait_contender_t;
static void contend_for_wait(void* arg) { wait_contender_t* contender = arg;
    size_t index = contender->index; if (keel_wait_op_try_complete(contender->op, KEEL_WAIT_COMPLETED, index, index + 100))
        INCREMENT(contender->winners, SEQ_CST);
}

static void test_wait_arbitration(void) {
    keel_wait_op_t op; CHECK(keel_wait_op_init(&op)); keel_carrier_wait_queue_t queue; keel_carrier_wait_queue_init(&queue);
    keel_carrier_wait_node_t first = {NULL, NULL, NULL, &op, 0, NULL, 0}; keel_carrier_wait_node_t second = {NULL, NULL, NULL, &op, 1, NULL, 0};
    keel_carrier_wait_queue_push(&queue, &first); keel_carrier_wait_queue_push(&queue, &second); CHECK(queue.head == &first && queue.tail == &second && queue.count == 2);
    TEST_ATOMIC(unsigned) winners = 0; wait_contender_t first_arm = {&op, &winners, 0}; wait_contender_t second_arm = {&op, &winners, 1};
    keel_os_thread_t a = start_thread(contend_for_wait, &first_arm); keel_os_thread_t b = start_thread(contend_for_wait, &second_arm);
    CHECK(keel_wait_op_park(&op, after_seconds(2)) == KEEL_WAIT_COMPLETED); keel_os_thread_join(a); keel_os_thread_join(b);
    CHECK(LOAD(winners, SEQ_CST) == 1 && op.winning_arm < 2 && op.result == op.winning_arm + 100); CHECK(keel_carrier_wait_queue_remove(&queue, &second) &&
            keel_carrier_wait_queue_remove(&queue, &first) && !queue.head && !queue.tail && queue.count == 0 && !keel_carrier_wait_queue_remove(&queue, &first));
    keel_wait_op_destroy(&op);
}

static void scoped_task(void* arg) {
    const uint64_t type = 8;
    keel_ctx_evidence_t entry = {type, arg};
    keel_evidence_binding_t binding;
    CHECK(keel_evidence_manager_get(type) == NULL);
    keel_evidence_ctx_push(&binding.frame, &binding.cleanup, &entry);
    keel_coro_yield();
    CHECK(keel_evidence_manager_get(type) == arg);
    keel_evidence_ctx_pop(&binding.frame, &binding.cleanup);
    CHECK(keel_evidence_manager_get(type) == NULL);
}

static void test_carrier_scope_reuse(void) {
    keel_local_sched_t* local = keel_local_sched_create(0);
    CHECK(local);
    unsigned values[2] = {1, 2};
    for (size_t wave = 0; wave < 2; ++wave) {
        SPAWN(local, local, scoped_task, &values[0]);
        SPAWN(local, local, scoped_task, &values[1]);
        CHECK(IDLE(local, local, 5));
    }
    CHECK(keel_local_sched_stack_stats(local).live_stacks == 0);
    keel_local_sched_destroy(local);
}

#if !defined(_WIN32)
static void check_stack_guard(void* address) {
    pid_t child = fork();
    CHECK(child >= 0);
    if (child == 0) {
        struct rlimit no_core = {0, 0};
        setrlimit(RLIMIT_CORE, &no_core);
        signal(SIGSEGV, SIG_DFL);
        signal(SIGBUS, SIG_DFL);
        *(volatile char*)address = 1;
        _exit(0);
    }
    int status;
    CHECK(waitpid(child, &status, 0) == child && WIFSIGNALED(status) &&
          (WTERMSIG(status) == SIGSEGV || WTERMSIG(status) == SIGBUS));
}

static void test_guarded_stack_batch(void) {
    enum { capacity = 8 };
    keel_stack_pool_t pool;
    CHECK(keel_stack_pool_init(&pool, capacity, KEEL_STACK_RECLAIM_DISABLED));
    keel_stack_t* stacks[capacity + 2];
    for (size_t i = 0; i < ARRAY_COUNT(stacks); ++i) {
        stacks[i] = keel_stack_acquire(&pool);
        CHECK(stacks[i]);
    }
    keel_stack_stats_t stats = keel_stack_pool_stats(&pool);
    CHECK(stats.total_allocated > ARRAY_COUNT(stacks) && stats.cached_stacks > 0);
    CHECK(stats.live_stacks == ARRAY_COUNT(stacks) && stats.pool_reused == 0);
    for (size_t i = capacity; i < ARRAY_COUNT(stacks); ++i) {
        check_stack_guard((char*)keel_stack_usable_low(stacks[i]) - 1);
    }
    for (size_t i = 0; i < ARRAY_COUNT(stacks); ++i) keel_stack_release(&pool, stacks[i]);
    stats = keel_stack_pool_stats(&pool);
    CHECK(stats.live_stacks == 0 && stats.cached_stacks == capacity);
    keel_stack_pool_destroy(&pool);
}
#endif

static void test_stack_pool(void) {
    keel_stack_pool_t pool; CHECK(keel_stack_pool_init(&pool, 2, 1)); keel_stack_t* stack = keel_stack_acquire(&pool); CHECK(stack != NULL);
    keel_machine_ctx_t machine = {0}; keel_stack_prepare(stack, &machine);
#if !defined(_WIN32)
    long page = sysconf(_SC_PAGESIZE);
    CHECK(page > 0 && machine.stack_bottom == (char*)machine.coro.stack_base + page);
    char* top_page = (char*)keel_stack_usable_top(stack) - page;
#if defined(__APPLE__)
    char residency = 0;
#else
    unsigned char residency = 0;
#endif
    CHECK(mincore(top_page, (size_t)page, &residency) == 0 && !(residency & 1));
    check_stack_guard(machine.coro.stack_base);
#endif
    keel_stack_release(&pool, stack); keel_stack_t* reused = keel_stack_acquire(&pool); CHECK(reused == stack); keel_stack_release(&pool, reused);
    keel_stack_stats_t stats = keel_stack_pool_stats(&pool); CHECK(stats.total_allocated == 1 && stats.pool_reused == 1 &&
            stats.live_stacks == 0 && stats.cached_stacks == 1);
    keel_stack_pool_destroy(&pool); CHECK(!pool.quota.head && pool.quota.stats.live_stacks == 0 &&
                                          pool.quota.stats.cached_stacks == 0);
}
#if defined(__linux__)
static size_t linux_mapping_count(void) {
    FILE* maps = fopen("/proc/self/maps", "r"); CHECK(maps); size_t count = 0; char buffer[4096];
    size_t bytes;
    while ((bytes = fread(buffer, 1, sizeof(buffer), maps)) != 0)
        for (size_t i = 0; i < bytes; ++i) count += buffer[i] == '\n';
    CHECK(!ferror(maps)); fclose(maps); return count;
}
#endif
#if !defined(_WIN32)
static int compare_addresses(const void* lhs, const void* rhs) {
    uintptr_t a = *(const uintptr_t*)lhs; uintptr_t b = *(const uintptr_t*)rhs; return (a > b) - (a < b);
}
#endif

static void test_slab_stack_scale(void) {
    CHECK(!keel_coro_set_slab_stack_size(4096));
#if defined(_WIN32)
    CHECK(!keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_DEFAULT_STACK_SIZE));
#else
    CHECK(keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_DEFAULT_STACK_SIZE)); keel_stack_pool_t pool; CHECK(keel_stack_pool_init(&pool, 0, 0));
    CHECK(keel_coro_set_slab_stack_size(0)); const size_t slot_count = 100000; keel_stack_t** stacks = malloc(slot_count * sizeof(*stacks));
    uintptr_t* addresses = malloc(slot_count * sizeof(*addresses)); CHECK(stacks && addresses);
#if defined(__linux__)
    const size_t maps_before = linux_mapping_count();
#endif
    for (size_t i = 0; i < slot_count; ++i) { keel_stack_t* stack = keel_stack_acquire(&pool);
        stacks[i] = stack; CHECK(stack); uintptr_t low = (uintptr_t)keel_stack_usable_low(stack); uintptr_t top = (uintptr_t)keel_stack_usable_top(stack);
        CHECK(top - low == KEEL_CORO_SLAB_DEFAULT_STACK_SIZE); addresses[i] = low; }
    qsort(addresses, slot_count, sizeof(*addresses), compare_addresses); bool overlaps = false;
    for (size_t i = 1; i < slot_count && !overlaps; ++i)
        overlaps = addresses[i] - addresses[i - 1] < KEEL_CORO_SLAB_DEFAULT_STACK_SIZE;
    CHECK(!overlaps); const keel_coro_slab_stats_t live = keel_stack_pool_slab_stats(&pool); CHECK(live.active_stacks == slot_count && live.slab_count < 800 &&
                live.slab_count * 128 >= slot_count && live.vma_count == live.slab_count);
#if defined(__linux__)
    CHECK(linux_mapping_count() < maps_before + 800);
#endif
    CHECK(keel_stack_pool_reclaim_all(&pool) == 0);
    for (size_t i = 0; i < slot_count; ++i) keel_stack_release(&pool, stacks[i]);
    CHECK(keel_stack_pool_reclaim_all(&pool) == live.slab_count * 128); const keel_coro_slab_stats_t idle = keel_stack_pool_slab_stats(&pool);
    CHECK(idle.active_stacks == 0 && idle.idle_slabs == live.slab_count && idle.reclaimed_slabs == live.slab_count && keel_stack_pool_reclaim_all(&pool) == 0);
    keel_stack_t* reused = keel_stack_acquire(&pool); CHECK(reused && keel_stack_pool_slab_stats(&pool).slab_count == live.slab_count); keel_stack_release(&pool, reused);
    keel_stack_pool_destroy(&pool); free(addresses); free(stacks);
#endif
}
typedef struct { keel_exec_rec_t* exec; keel_os_thread_id_t thread; uint64_t checksum; } NativeStackCall;
static void* native_stack_checksum(void* arg) { NativeStackCall* call = arg;
    CHECK(!keel_coro_current_stack_limit() && !keel_carrier_on_coro_stack()); CHECK(keel_os_thread_is_current(call->thread) && keel_task_current_exec() == call->exec);
    keel_coro_stack_check(SIZE_MAX); volatile uint8_t big[128 * 1024];
#if !defined(_WIN32)
    if (call->exec) { keel_machine_ctx_t native = {0};
        keel_carrier_copy_stack_bounds(&native); uintptr_t base = (uintptr_t)native.stack_bottom; uintptr_t buffer = (uintptr_t)big;
        CHECK(native.stack_bytes >= 8 * 1024 * 1024 && buffer >= base && buffer - base <= native.stack_bytes - sizeof(big));
    }
#endif
    for (size_t i = 0; i < sizeof(big); ++i) big[i] = (uint8_t)(i * 17 + 31);
    for (size_t i = 0; i < sizeof(big); ++i) call->checksum += big[i];
    return arg;
}
static void* nested_systemstack(void* arg) { return keel_systemstack_call(native_stack_checksum, arg); }
static void check_native_stack(void* (*fn)(void*)) {
    NativeStackCall call = {.exec = keel_task_current_exec(), .thread = keel_os_thread_id()};
    CHECK(keel_systemstack_call(fn, &call) == &call && call.checksum == UINT64_C(16711680));
}
#if !defined(_WIN32)
static int64_t check_oversized_frame(void* arg) {
    (void)arg; keel_coro_stack_check(SIZE_MAX); return 1;
}
#endif
static void run_systemstack_probe(void* arg) {
    (void)arg; const uintptr_t limit = keel_coro_current_stack_limit();
#if !defined(_WIN32)
    keel_stack_t* slot = keel_exec_stack(keel_task_current_exec()); uintptr_t base = (uintptr_t)keel_stack_usable_low(slot);
    CHECK(limit == base + KEEL_CORO_GUARD_SIZE && (uintptr_t)keel_stack_usable_top(slot) - base ==
                    KEEL_CORO_SLAB_SMALL_STACK_SIZE);
    keel_coro_stack_check(256); keel_trap_info_t info = {0}; CHECK(!keel_rt_isolate_call(check_oversized_frame, NULL, NULL, NULL, NULL, &info) &&
                info.kind == KEEL_TRAP_KIND_QUOTA_EXCEEDED && strcmp(info.message, "coroutine stack overflow") == 0);
#endif
    check_native_stack(nested_systemstack); CHECK(keel_carrier_on_coro_stack() && keel_coro_current_stack_limit() == limit);
}
static void run_nested_legacy_probe(void* arg) {
    (void)arg; keel_task_mgr_t nested; keel_task_mgr_init(&nested, KEEL_CONC_LOCAL, 1); CHECK(keel_task_mgr_spawn(&nested, run_systemstack_probe, NULL) == KEEL_SPAWN_OK);
    keel_task_mgr_shutdown(&nested);
}

static void test_systemstack(void) {
    check_native_stack(native_stack_checksum);
#if !defined(_WIN32)
    CHECK(keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_SMALL_STACK_SIZE));
#endif
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 0); CHECK(ws && SPAWNED(ws, ws, run_systemstack_probe, NULL) && SPAWNED(ws, ws, run_nested_legacy_probe, NULL));
    CHECK(IDLE(ws, ws, 5)); keel_ws_sched_destroy(ws); CHECK(keel_coro_set_slab_stack_size(0));
}
static void check_drained(keel_task_stats_t stats, uint64_t expected) {
    CHECK(stats.spawned_total == expected && stats.completed_total == expected && stats.active_tasks == 0);
}
#define DRAINED_DESTROY(kind, sched, count) do { \
    check_drained(keel_##kind##_sched_stats(sched), (count)); \
    keel_##kind##_sched_destroy(sched); \
} while (0)
static void deadline_task(void* arg) {
    bool expected_coro = *(bool*)arg; CHECK(keel_current_carrier().hooks->is_coro == expected_coro); keel_coro_yield(); keel_carrier_waker_t waker = arm_waker();
    CHECK(!keel_coro_park_with_waker(waker, after_ms(5))); drop_waker(waker);
}

#define TEST_DEADLINE(kind, create, is_coro) do { \
    bool expected_coro = (is_coro); \
    keel_##kind##_sched_t* sched = (create); \
    CHECK(sched && SPAWNED(kind, sched, deadline_task, &expected_coro)); \
    CHECK(IDLE(kind, sched, 2)); \
    check_drained(keel_##kind##_sched_stats(sched), 1); \
    keel_##kind##_sched_destroy(sched); \
} while (0)
static void test_scheduler_deadlines(void) {
    TEST_DEADLINE(ws, keel_ws_sched_create(1, 1), true); TEST_DEADLINE(local, keel_local_sched_create(1), true); TEST_DEADLINE(os, keel_os_sched_create(1), false);
}
typedef struct { test_semaphore_t parking; TEST_ATOMIC(bool) waiter_done, stop; bool notified; } DeadlineStarvation;
static void signal_park(void* arg, keel_switch_stage_t stage) {
    if (stage == KEEL_SWITCH_BEFORE_PARK) semaphore_release(arg);
}
static void deadline_waiter(void* arg) { DeadlineStarvation* test = arg;
    keel_carrier_set_switch_observer(signal_park, &test->parking); keel_carrier_waker_t waker = arm_waker();
    test->notified = keel_coro_park_with_waker(waker, after_ms(100)); clear_switch_observer(); drop_waker(waker); STORE(&test->waiter_done, true, RELEASE);
}
static void yielding_worker(void* arg) { DeadlineStarvation* test = arg;
    while (!LOAD(test->stop, ACQUIRE) && !LOAD(test->waiter_done, ACQUIRE)) { keel_coro_yield(); }
}

static void test_deadline_not_starved_by_yield(void) {
    DeadlineStarvation test = {.notified = true}; semaphore_init(&test.parking); keel_ws_sched_t* ws = keel_ws_sched_create(1, 0);
    CHECK(ws && SPAWNED(ws, ws, deadline_waiter, &test)); CHECK(semaphore_take(&test.parking, 2 * second_ns)); SPAWN(ws, ws, yielding_worker, &test);
    bool idle = keel_ws_sched_wait_idle(ws, after_ms(750)); STORE(&test.stop, true, RELEASE); if (!idle) CHECK(IDLE(ws, ws, 2));
    CHECK(idle && LOAD(test.waiter_done, ACQUIRE) && !test.notified); DRAINED_DESTROY(ws, ws, 2); semaphore_destroy(&test.parking);
}
static void change_fp_rounding(void* arg) {
    (void)arg; CHECK(fegetround() == FE_UPWARD); CHECK(fesetround(FE_DOWNWARD) == 0);
}

static void test_recycled_stack_fp_state(void) {
    const int original = fegetround(); keel_local_sched_t* local = keel_local_sched_create(1); CHECK(local && fesetround(FE_UPWARD) == 0);
    for (unsigned i = 0; i < 2; ++i) { CHECK(SPAWNED(local, local, change_fp_rounding, NULL) && IDLE(local, local, 2));
        CHECK(fegetround() == FE_UPWARD); }
    CHECK(keel_local_sched_stack_stats(local).pool_reused == 1); keel_local_sched_destroy(local); CHECK(fesetround(original) == 0);
}
typedef struct { uintptr_t record; keel_stack_t* stack; keel_carrier_waker_t stale; bool retain_waker; } Lease;
static void cancel_recycled_task(void* arg) { Lease* lease = arg;
    CHECK(!keel_task_is_canceled()); keel_exec_rec_t* rec = keel_task_current_exec(); lease->record = (uintptr_t)rec; lease->stack = keel_exec_stack(rec);
    if (lease->retain_waker) { lease->stale = arm_waker();
        keel_coro_disarm_waker(lease->stale); }
    keel_task_cancel_current();
}
static void run_recycled_task(keel_local_sched_t* local, Lease* lease) {
    CHECK(SPAWNED(local, local, cancel_recycled_task, lease) && IDLE(local, local, 2));
}
static void visit_recycled_task(void* arg) { INCREMENT((TEST_ATOMIC(size_t)*)arg, SEQ_CST); }

static void test_ws_reuses_idle_carrier(void) {
    if (!keel_stack_can_cache_locally(NULL)) return;
    keel_ws_sched_t* ws = create_ws(1, 0);
    Lease first = {0}, second = {0};
    SPAWN(ws, ws, cancel_recycled_task, &first);
    CHECK(IDLE(ws, ws, 5));
    SPAWN(ws, ws, cancel_recycled_task, &second);
    CHECK(IDLE(ws, ws, 5));
    CHECK(first.record == second.record && first.stack == second.stack);
    CHECK(keel_ws_sched_stack_stats(ws).total_allocated == 1);
    DRAINED_DESTROY(ws, ws, 2);
}

static void test_recycled_fiber_lifetime(void) {
    if (!keel_stack_can_cache_locally(NULL)) return;
    keel_local_sched_t* local = keel_local_sched_create(0); CHECK(local != NULL); Lease first = {0}, second = {.retain_waker = true}, third = {0};
    run_recycled_task(local, &first); run_recycled_task(local, &second); CHECK(first.record == second.record && first.stack == second.stack);
    run_recycled_task(local, &third); CHECK(second.record != third.record && keel_carrier_waker_phase(second.stale) == KEEL_CARRIER_DONE); keel_waker_wake(second.stale);
    const size_t burst = 10000; TEST_ATOMIC(size_t) visits = 0;
    for (size_t i = 0; i < burst; ++i) SPAWN(local, local, visit_recycled_task, &visits);
    CHECK(IDLE(local, local, 10) && LOAD(visits, SEQ_CST) == burst); const keel_stack_stats_t idle = keel_local_sched_stack_stats(local);
    CHECK(idle.live_stacks == 0 && idle.cached_stacks <= 64 + KEEL_EXEC_CACHE_CAPACITY); CHECK(keel_local_sched_reclaim_idle_stacks(local) == idle.cached_stacks);
    run_recycled_task(local, &third); keel_local_sched_destroy(local); keel_waker_wake(second.stale); keel_waker_release(second.stale);
}
typedef struct { keel_ws_sched_t* sched; test_semaphore_t main_arrived, worker_arrived, spawned, child_release, finish; } ReclaimRace;
static void reclaim_child(void* arg) { ReclaimRace* race = arg;
    ACQUIRE(&race->child_release);
}
static void reclaim_spawner(void* arg) { ReclaimRace* race = arg;
    semaphore_release(&race->worker_arrived); (void)semaphore_take(&race->main_arrived, 0); SPAWN(ws, race->sched, reclaim_child, race);
    semaphore_release(&race->spawned); ACQUIRE(&race->finish);
}
static void finish_immediately(void* arg) { (void)arg; }
static void block_worker(void* arg) { ACQUIRE((test_semaphore_t*)arg); }

static void test_concurrent_idle_stack_reclaim(void) {
    if (!keel_stack_can_cache_locally(NULL)) return;
    keel_ws_sched_t* sched = create_ws(1, 0); ReclaimRace race = {.sched = sched}; semaphore_init(&race.main_arrived); semaphore_init(&race.worker_arrived);
    semaphore_init(&race.spawned); semaphore_init(&race.child_release); semaphore_init(&race.finish); const unsigned rounds = 256;
    test_semaphore_t warm_gate;
    semaphore_init(&warm_gate);
    for (unsigned round = 0; round < rounds; ++round) {
        SPAWN(ws, sched, block_worker, &warm_gate);
        for (size_t i = 1; i < KEEL_EXEC_CACHE_CAPACITY; ++i) SPAWN(ws, sched, finish_immediately, NULL);
        semaphore_release(&warm_gate);
        CHECK(IDLE(ws, sched, 10)); CHECK(keel_ws_sched_stack_stats(sched).cached_stacks == KEEL_EXEC_CACHE_CAPACITY); SPAWN(ws, sched, reclaim_spawner, &race);
        /* Release neither side into the race until both have arrived. */
        semaphore_release(&race.main_arrived); (void)semaphore_take(&race.worker_arrived, 0); (void)keel_ws_sched_reclaim_idle_stacks(sched); ACQUIRE(&race.spawned);
        CHECK(keel_ws_sched_stack_stats(sched).cached_stacks == 0); semaphore_release(&race.child_release); semaphore_release(&race.finish); CHECK(IDLE(ws, sched, 10));
    }
    const keel_stack_stats_t idle = keel_ws_sched_stack_stats(sched); CHECK(keel_ws_sched_reclaim_idle_stacks(sched) == idle.cached_stacks &&
                keel_ws_sched_stack_stats(sched).cached_stacks == 0);
    keel_ws_sched_destroy(sched); semaphore_destroy(&race.finish); semaphore_destroy(&race.child_release); semaphore_destroy(&race.spawned);
    semaphore_destroy(&race.worker_arrived); semaphore_destroy(&race.main_arrived);
    semaphore_destroy(&warm_gate);
}
typedef enum {
    WAKE_BEFORE_PARK, WAKE_BEFORE_BLOCK, WAKE_AFTER_SWITCH, WAKE_STALE_WHILE_PARKED
} WakePoint;
enum { park_rounds = 10000, park_cases = 4, park_episodes = park_rounds * park_cases };
typedef struct {
    bool coroutine; test_semaphore_t published, acknowledged; keel_carrier_waker_t sent; WakePoint point;
    TEST_ATOMIC(unsigned) resumed; unsigned observed_switches; bool observing;
} ParkStress;
static void stress_publish(ParkStress* stress, bool wait_for_ack) {
    keel_waker_retain(stress->sent); semaphore_release(&stress->published); if (wait_for_ack) ACQUIRE(&stress->acknowledged);
}
static void stress_observer(void* arg, keel_switch_stage_t stage) {
    ParkStress* stress = arg; if (!stress->observing) return; if (stage == KEEL_SWITCH_AFTER_RETURN) ++stress->observed_switches;
    if ((stage == KEEL_SWITCH_BEFORE_PARK && stress->point == WAKE_BEFORE_BLOCK) || (stage == KEEL_SWITCH_AFTER_RETURN && stress->point == WAKE_AFTER_SWITCH)) {
        CHECK(keel_carrier_waker_phase(stress->sent) == KEEL_CARRIER_PARKING); stress_publish(stress, true); }
}
static void stress_waiter(void* arg) { ParkStress* stress = arg;
    CHECK(keel_current_carrier().hooks->is_coro == stress->coroutine); keel_carrier_set_switch_observer(stress_observer, arg);
    for (unsigned i = 0; i < park_episodes; ++i) { stress->point = (WakePoint)(i % park_cases);
        keel_carrier_waker_t waker = arm_waker(); stress->sent = waker; stress->observing = true;
        // A raw carrier's PARKED phase becomes observable only after the
        // condition wait releases its gate. That is its stack handoff.
        bool queued = stress->point == WAKE_STALE_WHILE_PARKED || (!stress->coroutine && stress->point == WAKE_AFTER_SWITCH);
        if (queued || stress->point == WAKE_BEFORE_PARK) stress_publish(stress, !queued);
        CHECK(keel_coro_park_with_waker(waker, after_seconds(10))); if (queued) ACQUIRE(&stress->acknowledged); CHECK(INCREMENT(&stress->resumed, RELAXED) == i);
        stress->observing = false; drop_waker(waker); }
    clear_switch_observer();
}
static void stress_notifier(void* arg) { ParkStress* stress = arg;
    keel_carrier_waker_t previous = {0};
    for (unsigned i = 0; i < park_episodes; ++i) { ACQUIRE(&stress->published);
        keel_carrier_waker_t waker = stress->sent; WakePoint point = stress->point; bool parked = point == WAKE_STALE_WHILE_PARKED ||
                      (!stress->coroutine && point == WAKE_AFTER_SWITCH);
        if (parked) WAIT_UNTIL(PARKED(waker));
        keel_waker_wake(previous); if (parked) CHECK(PARKED(waker)); keel_waker_wake(waker); keel_waker_wake(waker);
        keel_waker_release(previous); previous = waker; semaphore_release(&stress->acknowledged); }
    keel_waker_release(previous);
}


static void test_park_stress(void) {
    const bool modes[] = {true, false};
    for (size_t i = 0; i < ARRAY_COUNT(modes); ++i) { ParkStress stress = {.coroutine = modes[i]};
        semaphore_init(&stress.published); semaphore_init(&stress.acknowledged); if (stress.coroutine) {
            keel_ws_sched_t* ws = create_ws(4, 1); keel_os_thread_t notifier = start_thread(stress_notifier, &stress); SPAWN(ws, ws, stress_waiter, &stress);
            CHECK(IDLE(ws, ws, 30)); keel_os_thread_join(notifier); check_drained(keel_ws_sched_stats(ws), 1);
            CHECK(LOAD(stress.resumed, SEQ_CST) == park_episodes && stress.observed_switches == 3 * park_rounds); keel_ws_sched_destroy(ws);
        } else { keel_os_thread_t waiter = start_thread(stress_waiter, &stress);
            stress_notifier(&stress); keel_os_thread_join(waiter); CHECK(LOAD(stress.resumed, SEQ_CST) == park_episodes && stress.observed_switches == 0);
        }
        semaphore_destroy(&stress.acknowledged); semaphore_destroy(&stress.published); }
}
typedef struct { test_semaphore_t entered, leave; keel_os_thread_id_t id; } BlockWorker;
static void block_worker_init(BlockWorker* worker) { semaphore_init(&worker->entered); semaphore_init(&worker->leave); }
static void block_worker_destroy(BlockWorker* worker) { semaphore_destroy(&worker->leave); semaphore_destroy(&worker->entered); }
static void hold_worker(void* arg) { BlockWorker* worker = arg;
    worker->id = keel_os_thread_id(); semaphore_release(&worker->entered); ACQUIRE(&worker->leave);
}
typedef struct {
    keel_ws_sched_t* scheduler; BlockWorker owner_blocker; keel_os_thread_id_t original, resumed; keel_context_frame_t* task_frame;
    TEST_ATOMIC(unsigned) restored_roots; keel_domain_t domain; keel_chunk_mgr_t mem_mgr; keel_cancel_state_t cancel;
} Migration;

/* Keep the first root observed on each worker, as the C++ TLS does. */
#if defined(_WIN32)
static DWORD worker_root_key;
static void init_worker_root_key(void) {
    worker_root_key = TlsAlloc(); CHECK(worker_root_key != TLS_OUT_OF_INDEXES);
}
#define ROOT_GET() TlsGetValue(worker_root_key)
#define ROOT_SET(root) TlsSetValue(worker_root_key, root)
#define ROOT_DELETE() TlsFree(worker_root_key)
#else
static pthread_key_t worker_root_key;
static void init_worker_root_key(void) { CHECK(pthread_key_create(&worker_root_key, NULL) == 0); }
#define ROOT_GET() pthread_getspecific(worker_root_key)
#define ROOT_SET(root) (pthread_setspecific(worker_root_key, root) == 0)
#define ROOT_DELETE() (pthread_key_delete(worker_root_key) == 0)
#endif
static keel_context_frame_t* bind_worker_root(keel_context_frame_t* root) {
    keel_context_frame_t* saved = ROOT_GET(); if (saved) return saved; CHECK(ROOT_SET(root)); return root;
}
static void check_worker_root(void* arg, keel_switch_stage_t stage) {
    if (stage != KEEL_SWITCH_AFTER_RETURN) return;
    Migration* migration = arg; keel_context_frame_t* root = keel_current_frame();
    CHECK(root == bind_worker_root(root) && root != migration->task_frame && root->domain == NULL); CHECK(!keel_current_carrier().hooks->is_coro &&
            keel_rt_evaluate_trap("test", "scheduler root trap") == KEEL_TRAP_ISOLATE_TASK);
    INCREMENT(&migration->restored_roots, RELAXED);
}
static void migrating_task(void* arg) { Migration* migration = arg;
    keel_context_frame_t* initial_frame = keel_current_frame(); keel_context_frame_t frame = {
        .domain = &migration->domain, .mem_mgr = &migration->mem_mgr, .cancel_state = &migration->cancel, .deadline_ns = UINT64_C(0x123456789),
    }; *keel_current_frame_slot() = &frame; migration->task_frame = &frame;
    // Fetch the carrier ID out of line. The compiler can reuse a direct
    // pthread_self() result across a call that actually migrates the task.
    migration->original = keel_os_thread_id(); keel_rt_enter_shared_write_lock(); keel_carrier_set_switch_observer(check_worker_root, arg);
    CHECK(fesetround(FE_DOWNWARD) == 0); SPAWN(ws, migration->scheduler, hold_worker, &migration->owner_blocker); keel_coro_yield();
    migration->resumed = keel_os_thread_id(); CHECK(migration->original != migration->resumed);
    CHECK(keel_current_frame() == &frame && frame.domain == &migration->domain && frame.mem_mgr == &migration->mem_mgr && frame.cancel_state == &migration->cancel &&
            frame.deadline_ns == UINT64_C(0x123456789));
    CHECK(frame.shared_write_lock_depth == 1 && fegetround() == FE_DOWNWARD && keel_rt_evaluate_trap("test", "migrated task trap") == KEEL_TRAP_POISON_AND_ABORT);
    keel_rt_exit_shared_write_lock(); *keel_current_frame_slot() = initial_frame;
}

static void test_forced_migration(keel_ws_sched_t* ws) {
    BlockWorker other_workers[3]; init_worker_root_key();
    for (size_t i = 0; i < ARRAY_COUNT(other_workers); ++i) { BlockWorker* worker = &other_workers[i];
        block_worker_init(worker); SPAWN(ws, ws, hold_worker, worker); }
    for (size_t i = 0; i < ARRAY_COUNT(other_workers); ++i) ACQUIRE(&other_workers[i].entered);
    Migration migration = {.scheduler = ws}; block_worker_init(&migration.owner_blocker); SPAWN(ws, ws, migrating_task, &migration);
    ACQUIRE(&migration.owner_blocker.entered); CHECK(migration.owner_blocker.id == migration.original);
    // A is blocked. The first released worker must steal the yielded task.
    semaphore_release(&other_workers[0].leave); WAIT_UNTIL(LOAD(migration.restored_roots, RELAXED) == 2); semaphore_release(&migration.owner_blocker.leave);
    for (size_t i = 1; i < ARRAY_COUNT(other_workers); ++i) semaphore_release(&other_workers[i].leave);
    CHECK(IDLE(ws, ws, 10)); CHECK(migration.resumed == other_workers[0].id && keel_ws_sched_stats(ws).steal_count > 0); check_drained(keel_ws_sched_stats(ws), 5);
    block_worker_destroy(&migration.owner_blocker);
    for (size_t i = 0; i < ARRAY_COUNT(other_workers); ++i) block_worker_destroy(&other_workers[i]);
    CHECK(ROOT_DELETE());
}
typedef struct {
    keel_ws_sched_t* scheduler; keel_mpmc_chan_t* channel; BlockWorker owner_blocker; keel_os_thread_id_t before, after;
    int order[4]; size_t count; uintptr_t stack_limit;
} IsolatedMigration;
typedef struct { IsolatedMigration* test; int id; } MigrationCleanup;
static void record_migration_cleanup(void* arg, keel_cleanup_reason_t reason) {
    MigrationCleanup* cleanup = arg; IsolatedMigration* test = cleanup->test; CHECK(test->count < ARRAY_COUNT(test->order));
    CHECK(reason == (cleanup->id == 0 ? KEEL_CLEANUP_NORMAL : KEEL_CLEANUP_TRAP)); CHECK(keel_os_thread_is_current(test->after));
    test->order[test->count++] = cleanup->id;
}
static void push_cleanup_probe(keel_cleanup_node_t nodes[4], keel_cleanup_fn_t fn, void* entries[4]) {
    const keel_cleanup_kind_t kinds[] = {KEEL_CLEANUP_KIND_DEFER, KEEL_CLEANUP_KIND_ERRDEFER, KEEL_CLEANUP_KIND_USING, KEEL_CLEANUP_KIND_USING};
    for (size_t i = 0; i < 4; ++i) keel_cleanup_push(&nodes[i], kinds[i], fn, entries[i]);
    keel_cleanup_disarm(&nodes[3]);
}
static int64_t migrating_isolate_body(void* arg) { IsolatedMigration* test = arg;
    keel_cleanup_node_t nodes[4]; MigrationCleanup callbacks[] = {{test, 1}, {test, 2}, {test, 3}, {test, 4}};
    push_cleanup_probe(nodes, record_migration_cleanup, (void*[]){&callbacks[0], &callbacks[1], &callbacks[2], &callbacks[3]}); CHECK(fesetround(FE_UPWARD) == 0);
    SPAWN(ws, test->scheduler, hold_worker, &test->owner_blocker); int64_t value = 0; CHECK(RECV(test->channel, &value, 0) == KEEL_WAIT_OK && value == 42);
    test->after = keel_os_thread_id(); CHECK(test->after != test->before && fegetround() == FE_UPWARD); CHECK(keel_coro_current_stack_limit() == test->stack_limit);
    check_native_stack(native_stack_checksum); keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap after migration"); return 1;
}
static void migrating_isolate(void* arg) { IsolatedMigration* test = arg;
    test->before = keel_os_thread_id(); test->stack_limit = keel_coro_current_stack_limit(); keel_cleanup_node_t outer; MigrationCleanup outer_callback = {test, 0};
    keel_cleanup_push(&outer, KEEL_CLEANUP_KIND_DEFER, record_migration_cleanup, &outer_callback); int original_round = fegetround(); CHECK(fesetround(FE_DOWNWARD) == 0);
    keel_trap_info_t info = {0}; int64_t result = -1; CHECK(!keel_rt_isolate_call(migrating_isolate_body, arg, NULL, NULL, &result, &info) &&
                info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && result == 0 && info.pc_count > 0 && strcmp(info.message, "trap after migration") == 0);
    CHECK(keel_cleanup_top() == &outer && test->count == 3 && fegetround() == FE_DOWNWARD && keel_os_thread_is_current(test->after));
    keel_cleanup_unwind_to(NULL, KEEL_CLEANUP_NORMAL); const int expected_order[] = {3, 2, 1, 0}; bool ordered = true;
    for (size_t i = 0; i < ARRAY_COUNT(expected_order); ++i) ordered = ordered && test->order[i] == expected_order[i];
    CHECK(ordered); CHECK(fesetround(original_round) == 0);
}

static void test_isolate_migrates_after_park(void) {
    IsolatedMigration test = {0};
#if !defined(_WIN32)
    CHECK(keel_coro_set_slab_stack_size(KEEL_CORO_SLAB_DEFAULT_STACK_SIZE));
#endif
    test.scheduler = keel_ws_sched_create(2, 0); CHECK(keel_coro_set_slab_stack_size(0)); test.channel = keel_mpmc_chan_create(1); CHECK(test.scheduler && test.channel);
    BlockWorker receiver_worker; block_worker_init(&receiver_worker); block_worker_init(&test.owner_blocker); SPAWN(ws, test.scheduler, hold_worker, &receiver_worker);
    ACQUIRE(&receiver_worker.entered); SPAWN(ws, test.scheduler, migrating_isolate, &test); ACQUIRE(&test.owner_blocker.entered);
    CHECK(keel_mpmc_chan_try_send(test.channel, 42)); semaphore_release(&receiver_worker.leave); WAIT_UNTIL(keel_ws_sched_stats(test.scheduler).completed_total >= 2);
    semaphore_release(&test.owner_blocker.leave); CHECK(IDLE(ws, test.scheduler, 5));
    CHECK(test.before == test.owner_blocker.id && test.after == receiver_worker.id && test.count == 4); keel_ws_sched_destroy(test.scheduler);
    keel_mpmc_chan_destroy(test.channel); block_worker_destroy(&test.owner_blocker); block_worker_destroy(&receiver_worker);
}
enum { work_slices = 32, ops_per_slice = 1024 };
typedef struct { uint64_t result; unsigned slices; } ChurnTask;
static uint64_t work_slice(uint64_t val) {
    for (unsigned i = 0; i < ops_per_slice; ++i) val = (val ^ (val >> 17)) * UINT64_C(0x9e3779b97f4a7c15);
    return val;
}
static void churn_task(void* arg) { ChurnTask* task = arg;
    keel_context_frame_t* frame = keel_current_frame();
    for (unsigned i = 0; i < work_slices; ++i) { CHECK(keel_current_frame() == frame && task->slices == i);
        task->result = work_slice(task->result); ++task->slices; keel_coro_yield(); }
}

static void test_work_stealing_and_stack_churn(void) {
    keel_ws_sched_t* ws = keel_ws_sched_create(4, 0); CHECK(ws && keel_ws_sched_num_workers(ws) == 4); enum { batches = 3, batch_size = 24 };
    for (uint64_t batch = 0; batch < batches; ++batch) { ChurnTask tasks[batch_size] = {0};
        for (size_t i = 0; i < ARRAY_COUNT(tasks); ++i) { tasks[i].result = batch * batch_size + i + 1;
            SPAWN(ws, ws, churn_task, &tasks[i]); }
        CHECK(IDLE(ws, ws, 10));
        for (size_t i = 0; i < ARRAY_COUNT(tasks); ++i) { uint64_t expect = batch * batch_size + i + 1;
            for (unsigned slice = 0; slice < work_slices; ++slice) expect = work_slice(expect);
            CHECK(tasks[i].slices == work_slices && tasks[i].result == expect); }
    }
    keel_stack_stats_t stack_stats = keel_ws_sched_stack_stats(ws);
    CHECK(stack_stats.live_stacks == 0 && stack_stats.cached_stacks == 0);
    check_drained(keel_ws_sched_stats(ws), batches * batch_size); uint64_t dispatches = 0;
    for (size_t i = 0; i < keel_ws_sched_num_workers(ws); ++i) { keel_ws_worker_stats_t worker = {0};
        CHECK(keel_ws_sched_worker_stats(ws, i, &worker) && worker.dispatch_count > 0); dispatches += worker.dispatch_count;
    }
    CHECK(dispatches == batches * batch_size * (1 + work_slices)); keel_ws_sched_destroy(ws);
}
typedef struct { bool coroutine; keel_os_thread_id_t entered_on, resumed_on; test_semaphore_t armed; keel_carrier_waker_t waker; } RemoteWait;
static void remote_wait(void* arg) { RemoteWait* wait = arg;
    wait->entered_on = keel_os_thread_id(); CHECK(keel_current_carrier().hooks->is_coro == wait->coroutine); keel_context_frame_t* frame = keel_current_frame();
    keel_carrier_waker_t waker = arm_waker(); keel_waker_retain(waker); wait->waker = waker; semaphore_release(&wait->armed);
    CHECK(keel_coro_park_with_waker(waker, after_seconds(10))); drop_waker(waker); wait->resumed_on = keel_os_thread_id();
    CHECK(wait->entered_on == wait->resumed_on && keel_current_frame() == frame);
}
typedef struct { keel_local_sched_t* scheduler; RemoteWait* wait; test_semaphore_t admitted, may_wake; } local_notify_t;
static void local_notify(void* arg) { local_notify_t* notify = arg;
    SPAWN(local, notify->scheduler, remote_wait, notify->wait); CHECK(!keel_local_sched_wait_idle(notify->scheduler, 0)); semaphore_release(&notify->admitted);
    ACQUIRE(&notify->wait->armed); ACQUIRE(&notify->may_wake); CHECK(PARKED(notify->wait->waker)); keel_waker_wake(notify->wait->waker);
}

static void test_local_affinity(void) {
    keel_local_sched_t* local = keel_local_sched_create(1); CHECK(local != NULL); RemoteWait wait = {.coroutine = true};
    local_notify_t notify = {.scheduler = local, .wait = &wait}; semaphore_init(&wait.armed); semaphore_init(&notify.admitted); semaphore_init(&notify.may_wake);
    keel_os_thread_t notifier = start_thread(local_notify, &notify); ACQUIRE(&notify.admitted); CHECK(!keel_local_sched_wait_idle(local, after_ms(50)));
    keel_task_stats_t stats = keel_local_sched_stats(local); CHECK(stats.active_tasks == 1 && stats.spawned_total == 1 && stats.completed_total == 0);
    CHECK(keel_local_sched_spawn(local, remote_wait, &wait) == KEEL_SPAWN_OVERLOADED); semaphore_release(&notify.may_wake); CHECK(IDLE(local, local, 10));
    keel_os_thread_join(notifier); CHECK(keel_os_thread_is_current(wait.resumed_on)); check_drained(keel_local_sched_stats(local), 1);
    CHECK(keel_local_sched_stack_stats(local).live_stacks == 0); keel_local_sched_destroy(local);
    keel_waker_wake(wait.waker); // A retained waker is safe after its manager has been destroyed.
    keel_waker_release(wait.waker); semaphore_destroy(&notify.may_wake); semaphore_destroy(&notify.admitted); semaphore_destroy(&wait.armed);
}

static void test_os_manager(void) {
    keel_os_sched_t* os = keel_os_sched_create(2); CHECK(os != NULL); RemoteWait first = {0}, second = {0}; semaphore_init(&first.armed);
    semaphore_init(&second.armed); CHECK(SPAWNED(os, os, remote_wait, &first) && SPAWNED(os, os, remote_wait, &second)); ACQUIRE(&first.armed); ACQUIRE(&second.armed);
    CHECK(first.entered_on != second.entered_on && !keel_os_thread_is_current(first.entered_on) && !keel_os_thread_is_current(second.entered_on));
    WAIT_UNTIL(PARKED(first.waker) && PARKED(second.waker)); CHECK(keel_os_sched_spawn(os, remote_wait, &first) == KEEL_SPAWN_OVERLOADED);
    CHECK(!keel_os_sched_wait_idle(os, after_ms(1))); keel_waker_wake(first.waker); keel_waker_wake(second.waker); CHECK(IDLE(os, os, 10));
    DRAINED_DESTROY(os, os, 2); keel_waker_wake(first.waker); keel_waker_release(first.waker); keel_waker_release(second.waker);
    semaphore_destroy(&second.armed); semaphore_destroy(&first.armed);
}
static bool all_workers_sleeping(keel_ws_sched_t* ws) {
    for (size_t i = 0; i < keel_ws_sched_num_workers(ws); ++i) { keel_ws_worker_stats_t worker = {0};
        if (!keel_ws_sched_worker_stats(ws, i, &worker) || !worker.sleeping || worker.idle_wait_count == 0)
            return false; }
    return true;
}
static void visit_idle_worker(void* arg) { INCREMENT((TEST_ATOMIC(uint64_t)*)arg, SEQ_CST); }
static void produce_idle_work(void* arg) { keel_ws_sched_t* ws = arg;
    TEST_ATOMIC(uint64_t) visits = 0;
    for (uint64_t i = 1; i <= 128; ++i) { WAIT_UNTIL(all_workers_sleeping(ws));
        SPAWN(ws, ws, visit_idle_worker, &visits); CHECK(IDLE(ws, ws, 10) && LOAD(visits, SEQ_CST) == i); }
}

static void test_worker_idle_sleep(void) {
    keel_ws_sched_t* ws = create_ws(4, 0); WAIT_UNTIL(all_workers_sleeping(ws)); sleep_ms(20); CHECK(all_workers_sleeping(ws));
    keel_os_thread_t producer = start_thread(produce_idle_work, ws); keel_os_thread_join(producer); DRAINED_DESTROY(ws, ws, 128);
    keel_ws_sched_t* defaults = keel_ws_sched_create(0, 0); CHECK(defaults && keel_ws_sched_num_workers(defaults) >= 2); keel_ws_sched_destroy(defaults);
}
static void create_channels(keel_mpmc_chan_t** ping, keel_mpmc_chan_t** pong, size_t capacity) {
    *ping = keel_mpmc_chan_create(capacity); *pong = keel_mpmc_chan_create(capacity); CHECK(*ping && *pong);
}
static void destroy_channels(keel_mpmc_chan_t* ping, keel_mpmc_chan_t* pong) {
    keel_mpmc_chan_destroy(ping); keel_mpmc_chan_destroy(pong);
}
enum { pingpong_pairs = 4, pingpong_rounds = 20000 };
typedef struct { keel_mpmc_chan_t *ping, *pong; TEST_ATOMIC(unsigned) rounds; } PingPong;
static void pingpong_initiator(void* arg) { PingPong* pair = arg;
    for (unsigned i = 0; i < pingpong_rounds; ++i) { CHECK(SEND(pair->ping, i + 1, 0) == KEEL_WAIT_OK);
        int64_t value = 0; CHECK(RECV(pair->pong, &value, 0) == KEEL_WAIT_OK && value == (int64_t)(i + 1)); INCREMENT(&pair->rounds, RELAXED);
    }
}
static void pingpong_responder(void* arg) { PingPong* pair = arg;
    for (unsigned i = 0; i < pingpong_rounds; ++i) { int64_t value = 0;
        CHECK(RECV(pair->ping, &value, 0) == KEEL_WAIT_OK && value == (int64_t)(i + 1)); CHECK(SEND(pair->pong, value, 0) == KEEL_WAIT_OK);
    }
}

static void test_ws_pingpong_wake_stress(void) {
    keel_ws_sched_t* ws = create_ws(4, 0); PingPong pairs[pingpong_pairs] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(pairs); ++i) { PingPong* pair = &pairs[i];
        create_channels(&pair->ping, &pair->pong, 1); CHECK(SPAWNED(ws, ws, pingpong_initiator, pair) && SPAWNED(ws, ws, pingpong_responder, pair));
    }
    CHECK(IDLE(ws, ws, 30));
    for (size_t i = 0; i < ARRAY_COUNT(pairs); ++i) { PingPong* pair = &pairs[i];
        CHECK(LOAD(pair->rounds, RELAXED) == pingpong_rounds); }
    DRAINED_DESTROY(ws, ws, pingpong_pairs * 2);
    for (size_t i = 0; i < ARRAY_COUNT(pairs); ++i) { PingPong* pair = &pairs[i];
        destroy_channels(pair->ping, pair->pong); }
}
enum { destroy_race_tasks = 4, destroy_race_rounds = 100 };
typedef struct { test_semaphore_t armed; keel_carrier_waker_t waker; TEST_ATOMIC(bool) resumed; } DestroyRace;
static void destroy_race_task(void* arg) { DestroyRace* race = arg;
    keel_carrier_waker_t waker = arm_waker(); race->waker = waker; keel_waker_retain(waker); semaphore_release(&race->armed);
    bool notified = keel_coro_park_with_waker(waker, after_seconds(10)); drop_waker(waker); CHECK(notified); STORE(&race->resumed, true, RELEASE);
}
typedef struct { test_semaphore_t go; DestroyRace* races; } destroy_wake_t;
static bool destroy_tasks_parked(const DestroyRace* races) {
    for (size_t i = 0; i < destroy_race_tasks; ++i)
        if (!PARKED(races[i].waker)) return false;
    return true;
}
static void wake_destroy_tasks(void* arg) { destroy_wake_t* batch = arg;
    (void)semaphore_take(&batch->go, 0);
    for (size_t i = 0; i < destroy_race_tasks; ++i) keel_waker_wake(batch->races[i].waker);
    for (size_t i = 0; i < destroy_race_tasks; ++i) keel_waker_release(batch->races[i].waker);
}

static void test_wake_vs_destroy(void) {
    for (unsigned round = 0; round < destroy_race_rounds; ++round) { keel_ws_sched_t* ws = create_ws(4, 0);
        DestroyRace races[destroy_race_tasks] = {0};
        for (size_t i = 0; i < ARRAY_COUNT(races); ++i) { semaphore_init(&races[i].armed);
            SPAWN(ws, ws, destroy_race_task, &races[i]); }
        for (size_t i = 0; i < ARRAY_COUNT(races); ++i) ACQUIRE(&races[i].armed);
        WAIT_UNTIL(destroy_tasks_parked(races)); destroy_wake_t batch = {.races = races}; semaphore_init(&batch.go);
        keel_os_thread_t waker = start_thread(wake_destroy_tasks, &batch); semaphore_release(&batch.go); keel_ws_sched_destroy(ws); keel_os_thread_join(waker);
        semaphore_destroy(&batch.go);
        for (size_t i = 0; i < ARRAY_COUNT(races); ++i) { CHECK(LOAD(races[i].resumed, ACQUIRE));
            semaphore_destroy(&races[i].armed); }
    }
}
typedef struct {
    keel_mpmc_chan_t *ping, *pong; TEST_ATOMIC(bool) stop; TEST_ATOMIC(unsigned) pings, yields; keel_completion_t never;
    TEST_ATOMIC(bool) deadline_done, deadline_timed_out;
} RunNextFairness;
static const uint64_t fairness_wait_ns = 50000000;
static uint64_t fairness_deadline(void) { return keel_monotonic_now_ns() + fairness_wait_ns; }
static void fairness_ping(void* arg) { RunNextFairness* test = arg;
    while (!LOAD(test->stop, ACQUIRE)) {
        if (SEND(test->ping, 1, fairness_deadline()) != KEEL_WAIT_OK) break;
        int64_t value = 0; if (RECV(test->pong, &value, fairness_deadline()) != KEEL_WAIT_OK) break; INCREMENT(&test->pings, RELAXED);
    }
}
static void fairness_pong(void* arg) { RunNextFairness* test = arg;
    while (!LOAD(test->stop, ACQUIRE)) { int64_t value = 0;
        if (RECV(test->ping, &value, fairness_deadline()) != KEEL_WAIT_OK) break;
        if (SEND(test->pong, value, fairness_deadline()) != KEEL_WAIT_OK) break; }
}
static void fairness_deadline_task(void* arg) { RunNextFairness* test = arg;
    keel_wait_status_t status = keel_completion_wait(&test->never, NULL, (int64_t)after_ms(30)); STORE(&test->deadline_timed_out, status == KEEL_WAIT_TIMED_OUT, RELAXED);
    STORE(&test->deadline_done, true, RELEASE);
}
static void fairness_yielder(void* arg) { RunNextFairness* test = arg;
    while (!LOAD(test->stop, ACQUIRE)) { INCREMENT(&test->yields, RELAXED);
        keel_coro_yield(); }
}

static void test_run_next_fairness(void) {
    keel_ws_sched_t* ws = create_ws(1, 0); RunNextFairness test = {0}; create_channels(&test.ping, &test.pong, 1); keel_completion_init(&test.never);
    CHECK(SPAWNED(ws, ws, fairness_ping, &test) && SPAWNED(ws, ws, fairness_pong, &test) && SPAWNED(ws, ws, fairness_deadline_task, &test));
    WAIT_UNTIL(LOAD(test.pings, RELAXED) > 100); SPAWN(ws, ws, fairness_yielder, &test);
    WAIT_UNTIL(LOAD(test.deadline_done, ACQUIRE) && LOAD(test.yields, RELAXED) >= 1000); STORE(&test.stop, true, RELEASE); CHECK(IDLE(ws, ws, 10));
    CHECK(LOAD(test.deadline_timed_out, RELAXED)); DRAINED_DESTROY(ws, ws, 4); destroy_channels(test.ping, test.pong);
}
#if !defined(_WIN32)
static void test_below_sp_redzone_boundary(void) {
    if (!freeze_supported) return;
    keel_stack_t* stack = keel_stack_acquire(NULL); CHECK(stack); const size_t page = (size_t)sysconf(_SC_PAGESIZE); char* low = (char*)keel_stack_usable_low(stack);
    char* page_start = low + 2 * page; volatile char* redzone_byte = page_start - 1; *redzone_byte = 42; const size_t offsets[] = {0, 16, 112, 127};
    for (size_t i = 0; i < ARRAY_COUNT(offsets); ++i) { size_t offset = offsets[i];
        keel_machine_ctx_t saved = {0};
#if defined(__aarch64__) || defined(__arm64__)
        saved.coro.ctx.sp = page_start + offset;
#else
        saved.coro.ctx.rsp = page_start + offset;
#endif
        CHECK(keel_stack_reclaim_below_sp(stack, keel_stack_sp(&saved)) == 1); CHECK(*redzone_byte == 42); }
    CHECK(keel_stack_reclaim_below_sp(stack, low + 1) == 0); CHECK(keel_stack_reclaim_below_sp(stack, page_start + 128) == 2); keel_stack_release(NULL, stack);
}
typedef struct { uint64_t magic; size_t reclaimed; } ReclaimProbe;
static void deep_touch(unsigned depth, volatile char* sink) {
    volatile char block[2048]; block[0] = (char)depth; block[sizeof(block) - 1] = (char)(depth >> 1); if (depth) deep_touch(depth - 1, sink);
    *sink = (char)(*sink ^ block[0]);
}
static void reclaim_probe_task(void* arg) { ReclaimProbe* probe = arg;
    volatile char sink = 0; deep_touch(96, &sink); uint64_t live = probe->magic; uint64_t* live_ptr = &live;
    keel_exec_rec_t* rec = keel_current_carrier().carrier; probe->reclaimed = keel_stack_reclaim_below_sp(keel_exec_stack(rec), &live); CHECK(*live_ptr == probe->magic);
    *live_ptr ^= 1; CHECK(*live_ptr == (probe->magic ^ 1));
}

static void test_below_sp_reclaim(void) {
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 0); ReclaimProbe probe = {.magic = UINT64_C(0x9e3779b97f4a7c15)};
    CHECK(ws && SPAWNED(ws, ws, reclaim_probe_task, &probe)); CHECK(IDLE(ws, ws, 5)); if (freeze_supported) CHECK(probe.reclaimed > 0); DRAINED_DESTROY(ws, ws, 1);
}
static void wait_stack_profile(void* arg) { CHECK(COMPLETED(arg)); }
static void run_stack_profile(bool reclaim, bool freeze, bool slab) {
    keel_local_sched_t* sched = keel_local_sched_create(0); CHECK(sched); CHECK((keel_local_sched_slab_stats(sched).stack_size != 0) == slab);
    keel_completion_t gate; keel_completion_init(&gate); SPAWN(local, sched, wait_stack_profile, &gate); CHECK(!keel_local_sched_wait_idle(sched, after_ms(5)));
    const keel_stack_stats_t stats = keel_local_sched_stack_stats(sched); CHECK((stats.reclaimed_pages > 0) == reclaim); CHECK((stats.freeze_count > 0) == freeze);
    CHECK(stats.live_stacks == 1); keel_completion_signal(&gate); CHECK(IDLE(local, sched, 1)); keel_local_sched_destroy(sched);
}

static void test_runtime_stack_profiles(void) {
    if (!freeze_supported) return;
    const char* const options[] = {"KEEL_STACK_RECLAIM_WATERMARK", "KEEL_CORO_FREEZE", "KEEL_STACK_SLAB", "KEEL_CORO_SLAB_STACKS"};
    char* previous[ARRAY_COUNT(options)] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(options); ++i) { const char* value = getenv(options[i]);
        if (value) { previous[i] = strdup(value);
            CHECK(previous[i]); }
        CHECK(unsetenv(options[i]) == 0); }
    const struct { size_t option;
        const char* value; bool reclaim, freeze, slab;
    } profiles[] = { {0, NULL, false, false, false}, {0, "8junk", false, false, false}, {0, "0", true, false, false}, {1, "1", false, true, false},
        {3, "1", false, false, true}, {2, "0", false, true, false}, {2, "1", false, false, true},
    };
    for (size_t i = 0; i < ARRAY_COUNT(profiles); ++i) {
        if (profiles[i].value) CHECK(setenv(options[profiles[i].option], profiles[i].value, 1) == 0);
        run_stack_profile(profiles[i].reclaim, profiles[i].freeze, profiles[i].slab); }
    for (size_t i = 0; i < ARRAY_COUNT(options); ++i) {
        CHECK((previous[i] ? setenv(options[i], previous[i], 1) : unsetenv(options[i])) == 0); free(previous[i]); }
}
#endif
enum { freeze_tasks = 5000, local_freeze_tasks = 1000 };
typedef struct { keel_completion_t* gate; uint64_t index, canary; TEST_ATOMIC(unsigned)* resumed; bool check_alias; } FreezeTask;
static void freeze_task(void* arg) { FreezeTask* task = arg;
    volatile uint64_t local = task->canary ^ task->index; volatile uint64_t* local_ptr = &local; CHECK(COMPLETED(task->gate));
    CHECK(*local_ptr == (task->canary ^ task->index));
    if (task->check_alias) { *local_ptr ^= task->index;
        CHECK(local == task->canary); }
    INCREMENT(task->resumed, RELAXED);
}
static keel_ws_sched_t* create_freezing_ws(size_t workers) {
    keel_ws_sched_t* ws = keel_ws_sched_create(workers, 0); CHECK(ws != NULL); keel_ws_sched_set_freeze(ws, true); return ws;
}

static void test_ws_freeze_scale(void) {
    keel_ws_sched_t* ws = create_freezing_ws(4); keel_completion_t gate; keel_completion_init(&gate); FreezeTask* tasks = calloc(freeze_tasks, sizeof(*tasks));
    CHECK(tasks); TEST_ATOMIC(unsigned) resumed = 0;
    for (unsigned i = 0; i < freeze_tasks; ++i) {
        tasks[i] = (FreezeTask){&gate, i, UINT64_C(0x5a5a000000000000), &resumed, true}; SPAWN(ws, ws, freeze_task, &tasks[i]);
    }
    WAIT_FOR(30 * second_ns, keel_ws_sched_stack_stats(ws).freeze_count >= freeze_tasks); keel_stack_stats_t frozen = keel_ws_sched_stack_stats(ws);
    CHECK(frozen.frozen_live == freeze_tasks); CHECK(frozen.live_stacks <= 4); CHECK(frozen.frozen_bytes_peak / freeze_tasks < 4096); keel_completion_signal(&gate);
    CHECK(IDLE(ws, ws, 30)); keel_stack_stats_t drained = keel_ws_sched_stack_stats(ws); CHECK(drained.thaw_count == freeze_tasks && drained.frozen_live == 0 &&
                LOAD(resumed, RELAXED) == freeze_tasks);
    DRAINED_DESTROY(ws, ws, freeze_tasks); free(tasks);
}
typedef struct { keel_completion_t never; volatile int local; bool resumed; } PromotionTask;
static keel_wait_status_t wait_for_completion_or_deadline(keel_completion_t* gate, uint64_t deadline, size_t* arm) {
    keel_select_arm_t arms[] = { {.kind = KEEL_SELECT_COMPLETION, .as.completion = gate}, {.kind = KEEL_SELECT_DEADLINE, .as.deadline_ns = (int64_t)deadline},
    }; return keel_select_wait(arms, ARRAY_COUNT(arms), NULL, 0, arm);
}
static void promotion_task(void* arg) { PromotionTask* task = arg;
    volatile int* local_ptr = &task->local; size_t winner = KEEL_SELECT_NO_ARM;
    CHECK(wait_for_completion_or_deadline(&task->never, after_ms(50), &winner) == KEEL_SYNC_WAIT_TIMED_OUT); CHECK(winner == 1 && *local_ptr == 7); task->resumed = true;
}

static void test_pin_freeze_promotion(void) {
    keel_ws_sched_t* ws = create_freezing_ws(1); PromotionTask task = {.local = 7}; keel_completion_init(&task.never); SPAWN(ws, ws, promotion_task, &task);
    CHECK(IDLE(ws, ws, 10) && task.resumed); CHECK(keel_ws_sched_stack_stats(ws).pin_promotions >= 1); DRAINED_DESTROY(ws, ws, 1);
}
static void mark_carrier_park(void* arg, keel_switch_stage_t stage) {
    TEST_ATOMIC(bool)* parked = arg;
    if (stage == KEEL_SWITCH_BEFORE_PARK) STORE(parked, true, RELEASE);
}
typedef struct { keel_completion_t gate; TEST_ATOMIC(bool) parked; TEST_ATOMIC(unsigned)* resumed; } PinnedHomeTask;
static void pinned_home_task(void* arg) { PinnedHomeTask* task = arg;
    volatile uint64_t local = UINT64_C(0x6161000000000000); volatile uint64_t* local_ptr = &local; keel_carrier_set_switch_observer(mark_carrier_park, &task->parked);
    size_t winner = KEEL_SELECT_NO_ARM; keel_wait_status_t status = wait_for_completion_or_deadline(&task->gate, after_seconds(30), &winner); clear_switch_observer();
    CHECK(status == KEEL_WAIT_OK && winner == 0 && *local_ptr == UINT64_C(0x6161000000000000)); INCREMENT(task->resumed, RELAXED);
}

static void test_frozen_sibling_waits_for_pinned_home_ws(void) {
    keel_ws_sched_t* ws = create_freezing_ws(1); keel_completion_t sibling_gate; keel_completion_init(&sibling_gate); TEST_ATOMIC(unsigned) resumed = 0;
    FreezeTask sibling = {&sibling_gate, 7, UINT64_C(0x5151000000000000), &resumed, false}; SPAWN(ws, ws, freeze_task, &sibling);
    WAIT_UNTIL(keel_ws_sched_stack_stats(ws).freeze_count >= 1); PinnedHomeTask pinned = {.resumed = &resumed}; keel_completion_init(&pinned.gate);
    SPAWN(ws, ws, pinned_home_task, &pinned); WAIT_UNTIL(LOAD(pinned.parked, ACQUIRE)); keel_ws_worker_stats_t before = {0};
    CHECK(keel_ws_sched_worker_stats(ws, 0, &before)); keel_completion_signal(&sibling_gate); keel_ws_worker_stats_t now = {0};
    WAIT_UNTIL(keel_ws_sched_worker_stats(ws, 0, &now) && now.dispatch_count > before.dispatch_count); keel_ws_worker_stats_t baseline = {0};
    CHECK(keel_ws_sched_worker_stats(ws, 0, &baseline)); sleep_ms(200); keel_ws_worker_stats_t after = {0}; CHECK(keel_ws_sched_worker_stats(ws, 0, &after));
    CHECK(after.dispatch_count - baseline.dispatch_count < 100); keel_completion_signal(&pinned.gate); CHECK(IDLE(ws, ws, 10)); CHECK(LOAD(resumed, RELAXED) == 2);
    DRAINED_DESTROY(ws, ws, 2);
}
#if !defined(_WIN32)
static double cpu_ms(const struct rusage* usage) {
    return (usage->ru_utime.tv_sec + usage->ru_stime.tv_sec) * 1000.0 +
           (usage->ru_utime.tv_usec + usage->ru_stime.tv_usec) / 1000.0;
}
#endif

static void test_frozen_sibling_waits_for_pinned_home_local(void) {
    keel_local_sched_t* local = keel_local_sched_create(0); CHECK(local != NULL); keel_local_sched_set_freeze(local, true);
    keel_completion_t sibling_gate; keel_completion_init(&sibling_gate); TEST_ATOMIC(unsigned) resumed = 0;
    FreezeTask sibling = {&sibling_gate, 9, UINT64_C(0x5151000000000000), &resumed, false}; SPAWN(local, local, freeze_task, &sibling);
    PUMP_UNTIL(local, keel_local_sched_stack_stats(local).freeze_count >= 1); PinnedHomeTask pinned = {.resumed = &resumed}; keel_completion_init(&pinned.gate);
    SPAWN(local, local, pinned_home_task, &pinned); PUMP_UNTIL(local, LOAD(pinned.parked, ACQUIRE)); keel_completion_signal(&sibling_gate);
#if !defined(_WIN32)
    struct rusage before = {0}; struct rusage after = {0}; CHECK(getrusage(RUSAGE_SELF, &before) == 0);
#endif
    (void)keel_local_sched_wait_idle(local, after_ms(200));
#if !defined(_WIN32)
    CHECK(getrusage(RUSAGE_SELF, &after) == 0); CHECK(cpu_ms(&after) - cpu_ms(&before) < 80.0);
#endif
    keel_completion_signal(&pinned.gate); CHECK(IDLE(local, local, 10)); CHECK(LOAD(resumed, RELAXED) == 2); DRAINED_DESTROY(local, local, 2);
}
enum { yield_pairs = 2, yield_rounds = 50 };
typedef struct { keel_mpmc_chan_t *ping, *pong; bool initiator; TEST_ATOMIC(unsigned)* done; } YieldPingPong;
static void check_yield_locals(const volatile uint64_t* locals, uint64_t seed) {
    for (unsigned i = 0; i < 8; ++i) CHECK(locals[i] == (seed ^ i));
}
static void yield_pingpong_task(void* arg) { YieldPingPong* task = arg;
    uint64_t seed = UINT64_C(0x7373000000000000) ^ (task->initiator ? 1u : 2u); volatile uint64_t locals[8];
    for (unsigned i = 0; i < 8; ++i) locals[i] = seed ^ i;
    uint64_t deadline = after_seconds(10);
    for (unsigned i = 0; i < yield_rounds; ++i) {
        if (task->initiator) { keel_coro_yield();
            check_yield_locals(locals, seed); CHECK(SEND(task->ping, (int64_t)(i + 1), deadline) == KEEL_WAIT_OK); int64_t value = 0;
            CHECK(RECV(task->pong, &value, deadline) == KEEL_WAIT_OK && value == (int64_t)(i + 1));
        } else { int64_t value = 0;
            CHECK(RECV(task->ping, &value, deadline) == KEEL_WAIT_OK && value == (int64_t)(i + 1)); keel_coro_yield(); check_yield_locals(locals, seed);
            CHECK(SEND(task->pong, value, deadline) == KEEL_WAIT_OK); }
        check_yield_locals(locals, seed); }
    INCREMENT(task->done, RELAXED);
}

static void test_freeze_yield_channel_race(void) {
    keel_ws_sched_t* ws = create_freezing_ws(1); YieldPingPong tasks[yield_pairs * 2] = {0}; keel_mpmc_chan_t* ping[yield_pairs] = {0};
    keel_mpmc_chan_t* pong[yield_pairs] = {0}; TEST_ATOMIC(unsigned) done = 0;
    for (unsigned i = 0; i < yield_pairs; ++i) { create_channels(&ping[i], &pong[i], 0);
        tasks[i * 2] = (YieldPingPong){ping[i], pong[i], true, &done}; tasks[i * 2 + 1] = (YieldPingPong){ping[i], pong[i], false, &done};
        CHECK(SPAWNED(ws, ws, yield_pingpong_task, &tasks[i * 2]) && SPAWNED(ws, ws, yield_pingpong_task, &tasks[i * 2 + 1]));
    }
    CHECK(IDLE(ws, ws, 30) && LOAD(done, RELAXED) == yield_pairs * 2); DRAINED_DESTROY(ws, ws, yield_pairs * 2);
    for (unsigned i = 0; i < yield_pairs; ++i) destroy_channels(ping[i], pong[i]);
}
typedef struct { test_semaphore_t* release; volatile uint64_t sentinel; volatile int64_t result; } StackOffloadCall;
static int64_t stack_offload_probe(void* arg) { StackOffloadCall* call = arg;
    CHECK(!keel_current_carrier().hooks->is_coro); if (call->release) ACQUIRE(call->release); call->result = 42; return 42;
}
typedef struct { keel_offload_pool_t* pool; test_semaphore_t* release; TEST_ATOMIC(bool) parked, done; } OffloadFreezeTask;
static void offload_freeze_task(void* arg) { OffloadFreezeTask* task = arg;
    StackOffloadCall call = {.release = task->release, .sentinel = UINT64_C(0x1919000000000000)}; keel_carrier_set_switch_observer(mark_carrier_park, &task->parked);
    int64_t result = -1; keel_io_err_t status = keel_offload_pool_run(task->pool, stack_offload_probe, &call, NULL, &result); clear_switch_observer();
    CHECK(status == KEEL_IO_OK && result == 42 && call.result == 42 && call.sentinel == UINT64_C(0x1919000000000000)); STORE(&task->done, true, RELEASE);
}

static void test_offload_pin_in_freeze_mode(void) {
    keel_offload_pool_t* pool = keel_offload_pool_create(1, 1); keel_ws_sched_t* ws = keel_ws_sched_create(1, 0); CHECK(pool && ws); keel_ws_sched_set_freeze(ws, true);
    keel_completion_t sibling_gate; keel_completion_init(&sibling_gate); TEST_ATOMIC(unsigned) resumed = 0; FreezeTask siblings[2] = {
        {&sibling_gate, 1, UINT64_C(0x5151000000000000), &resumed, false}, {&sibling_gate, 2, UINT64_C(0x5151000000000000), &resumed, false},
    };
    for (size_t i = 0; i < ARRAY_COUNT(siblings); ++i) SPAWN(ws, ws, freeze_task, &siblings[i]);
    WAIT_UNTIL(keel_ws_sched_stack_stats(ws).freeze_count >= ARRAY_COUNT(siblings)); test_semaphore_t release; semaphore_init(&release);
    OffloadFreezeTask task = {.pool = pool, .release = &release}; SPAWN(ws, ws, offload_freeze_task, &task); WAIT_UNTIL(LOAD(task.parked, ACQUIRE));
    CHECK(keel_ws_sched_stack_stats(ws).freeze_count == ARRAY_COUNT(siblings)); semaphore_release(&release); WAIT_UNTIL(LOAD(task.done, ACQUIRE));
    keel_completion_signal(&sibling_gate); CHECK(IDLE(ws, ws, 10)); CHECK(LOAD(resumed, RELAXED) == ARRAY_COUNT(siblings));
    DRAINED_DESTROY(ws, ws, ARRAY_COUNT(siblings) + 1); keel_offload_pool_destroy(pool); semaphore_destroy(&release);
}

static void test_local_freeze_scale(void) {
    keel_local_sched_t* local = keel_local_sched_create(0); CHECK(local != NULL); keel_local_sched_set_freeze(local, true);
    keel_completion_t gate; keel_completion_init(&gate); FreezeTask* tasks = calloc(local_freeze_tasks, sizeof(*tasks)); CHECK(tasks);
    TEST_ATOMIC(unsigned) resumed = 0;
    for (unsigned i = 0; i < local_freeze_tasks; ++i) {
        tasks[i] = (FreezeTask){&gate, i, UINT64_C(0x1234000000000000), &resumed, false}; SPAWN(local, local, freeze_task, &tasks[i]);
    }
    POLL_UNTIL(after_seconds(20), keel_local_sched_stack_stats(local).freeze_count >= local_freeze_tasks, (void)keel_local_sched_wait_idle(local, after_ms(10)));
    keel_stack_stats_t frozen = keel_local_sched_stack_stats(local); CHECK(frozen.freeze_count == local_freeze_tasks && frozen.frozen_live == local_freeze_tasks);
    CHECK(frozen.live_stacks == 1); keel_completion_signal(&gate); CHECK(IDLE(local, local, 20) && LOAD(resumed, RELAXED) == local_freeze_tasks);
    keel_stack_stats_t drained = keel_local_sched_stack_stats(local); CHECK(drained.thaw_count == local_freeze_tasks && drained.frozen_live == 0);
    DRAINED_DESTROY(local, local, local_freeze_tasks); free(tasks);
}
enum { channel_freeze_tasks = 500 };
typedef struct { keel_mpmc_chan_t* channel; uint64_t index; TEST_ATOMIC(unsigned)* resumed; } ChannelFreezeTask;
static void channel_freeze_task(void* arg) { ChannelFreezeTask* task = arg;
    volatile uint64_t local = UINT64_C(0x0f0f000000000000) ^ task->index; volatile uint64_t* local_ptr = &local; int64_t received = -1;
    CHECK(RECV(task->channel, &received, 0) == KEEL_WAIT_OK); CHECK(received >= 1 && received <= (int64_t)channel_freeze_tasks);
    CHECK(*local_ptr == (UINT64_C(0x0f0f000000000000) ^ task->index)); INCREMENT(task->resumed, RELAXED);
}

static void test_channel_freeze(void) {
    keel_mpmc_chan_t* channel = keel_mpmc_chan_create(channel_freeze_tasks); CHECK(channel != NULL); keel_ws_sched_t* ws = create_freezing_ws(4);
    ChannelFreezeTask* tasks = calloc(channel_freeze_tasks, sizeof(*tasks)); CHECK(tasks); TEST_ATOMIC(unsigned) resumed = 0;
    for (unsigned i = 0; i < channel_freeze_tasks; ++i) { tasks[i] = (ChannelFreezeTask){channel, i, &resumed};
        SPAWN(ws, ws, channel_freeze_task, &tasks[i]); }
    WAIT_FOR(30 * second_ns, keel_ws_sched_stack_stats(ws).freeze_count >= channel_freeze_tasks);
    for (unsigned i = 0; i < channel_freeze_tasks; ++i)
        CHECK(keel_mpmc_chan_try_send(channel, (int64_t)(i + 1)));
    CHECK(IDLE(ws, ws, 30) && LOAD(resumed, RELAXED) == channel_freeze_tasks); DRAINED_DESTROY(ws, ws, channel_freeze_tasks); keel_mpmc_chan_destroy(channel);
    free(tasks);
}
typedef struct {
    keel_sim_chaos_t control; keel_local_sched_t* scheduler; keel_mutex_t lock; size_t lock_acquisitions, lock_contentions, random_cancels, quota_traps, budget_traps;
    size_t children_done; bool scope_waiting;
} ChaosRun;
enum { chaos_children = 6 };
typedef struct { ChaosRun* run; uint64_t id; bool scope_waiter; } ChaosTask;
typedef struct { ChaosTask* task; bool inject_fault; unsigned order[4]; size_t count; } ChaosCleanup;
typedef struct { ChaosCleanup* audit; unsigned id; } ChaosCleanupEntry;
static void chaos_cleanup(void* arg, keel_cleanup_reason_t reason) {
    ChaosCleanupEntry* entry = arg; ChaosCleanup* audit = entry->audit; keel_sim_chaos_t* control = &audit->task->run->control;
    keel_sim_chaos_observe(control, KEEL_SIM_CHAOS_TRACE, audit->task->id, (entry->id << 8) | (unsigned)reason); if (audit->count < ARRAY_COUNT(audit->order))
        audit->order[audit->count] = (entry->id << 8) | (unsigned)reason;
    ++audit->count;
}
static int64_t chaos_isolated_body(void* arg) { ChaosCleanup* audit = arg;
    keel_cleanup_node_t* mark = keel_cleanup_top(); keel_cleanup_node_t nodes[4]; ChaosCleanupEntry entries[] = {{audit, 1}, {audit, 2}, {audit, 3}, {audit, 4}};
    push_cleanup_probe(nodes, chaos_cleanup, (void*[]){&entries[0], &entries[1], &entries[2], &entries[3]}); keel_sim_chaos_checkpoint(KEEL_SIM_CHAOS_YIELD_POINT);
    if (audit->inject_fault) keel_sim_chaos_checkpoint(KEEL_SIM_CHAOS_QUOTA_POINT);
    keel_cleanup_unwind_to(mark, KEEL_CLEANUP_NORMAL); return 42;
}
static void chaos_check_cleanup(ChaosTask* task, bool inject_fault) {
    ChaosRun* run = task->run; ChaosCleanup audit = {.task = task, .inject_fault = inject_fault}; keel_cleanup_node_t* mark = keel_cleanup_top();
    keel_trap_info_t trap = {0}; int64_t result = 0; const bool normal = keel_rt_isolate_call(chaos_isolated_body, &audit, NULL, NULL, &result, &trap);
    const unsigned reason = (unsigned)(normal ? KEEL_CLEANUP_NORMAL : KEEL_CLEANUP_TRAP);
    const unsigned expected[4] = { (3u << 8) | reason, ((normal ? 1u : 2u) << 8) | reason, normal ? 0u : (1u << 8) | reason, 0u }; bool ordered = true;
    for (size_t i = 0; i < ARRAY_COUNT(expected); ++i) ordered = ordered && audit.order[i] == expected[i];
    if (audit.count != (normal ? 2u : 3u) || !ordered || keel_cleanup_top() != mark)
        keel_sim_chaos_observe(&run->control, KEEL_SIM_CHAOS_CLEANUP_MISMATCH, task->id, audit.count);
    if (normal) CHECK(result == 42);
    else { CHECK(inject_fault && trap.kind == KEEL_TRAP_KIND_QUOTA_EXCEEDED);
        const char* message = trap.message; if (strcmp(message, "simulation quota exceeded") == 0) ++run->quota_traps;
        else if (strcmp(message, "simulation budget exhausted") == 0) ++run->budget_traps;
        else fail_check("unexpected chaos trap diagnostic", __LINE__);
        keel_sim_chaos_observe(&run->control, KEEL_SIM_CHAOS_TRAP_ISOLATED, task->id, trap.kind); }
}
static bool chaos_interruptible_wait(ChaosRun* run, bool prewake) {
    keel_carrier_waker_t waker = arm_waker(); if (prewake) keel_waker_wake(waker);
    else run->scope_waiting = true;
    bool woke = keel_coro_park_interruptible(waker, 0); drop_waker(waker); return woke;
}
static void* chaos_native_call(void* arg) { ChaosTask* task = arg;
    if (keel_coro_current_stack_limit() || keel_carrier_on_coro_stack())
        keel_sim_chaos_observe(&task->run->control, KEEL_SIM_CHAOS_DMA_OR_STACK_VIOLATION, task->id, 0);
    keel_sim_chaos_observe(&task->run->control, KEEL_SIM_CHAOS_TRACE, task->id, 0x400); return arg;
}
static int chaos_child(keel_cancel_state_t* cancel, void* arg, int64_t* out) {
    (void)cancel; (void)out; ChaosTask* task = arg; ChaosRun* run = task->run;
    const uintptr_t limit = keel_coro_current_stack_limit(); const uint64_t expected_canary = UINT64_C(0x4aa5feedcc99) ^ task->id;
    volatile uint64_t canary = expected_canary; keel_coro_stack_check(512); chaos_check_cleanup(task, false); chaos_check_cleanup(task, true);
    uint64_t prev_shield = keel_cancel_shield_enter(2 * second_ns); if (atomic_load_explicit(&run->lock.locked, memory_order_seq_cst)) {
        ++run->lock_contentions; keel_sim_chaos_observe(&run->control, KEEL_SIM_CHAOS_TRACE, task->id, 0x500); }
    CHECK(keel_mutex_lock(&run->lock)); ++run->lock_acquisitions; keel_sim_chaos_checkpoint(KEEL_SIM_CHAOS_LOCK_POINT); keel_mutex_unlock(&run->lock);
    keel_cancel_shield_leave(prev_shield); if (keel_current_frame()->shared_write_lock_depth)
        keel_sim_chaos_observe(&run->control, KEEL_SIM_CHAOS_DIRTY_LOCK, task->id, 0);
    if (task->scope_waiter)
        CHECK(!keel_task_is_canceled() && !chaos_interruptible_wait(run, false) && keel_task_is_canceled());
    else { bool was_canceled = keel_task_is_canceled();
        keel_sim_chaos_checkpoint(KEEL_SIM_CHAOS_CANCEL_POINT); run->random_cancels += !was_canceled && keel_task_is_canceled();
    }
    if (keel_task_is_canceled()) { CHECK(!chaos_interruptible_wait(run, true));
        prev_shield = keel_cancel_shield_enter(2 * second_ns); CHECK(!keel_task_is_canceled() && chaos_interruptible_wait(run, true));
        keel_cancel_shield_leave(prev_shield); CHECK(keel_task_is_canceled() && !chaos_interruptible_wait(run, true));
        keel_sim_chaos_observe(&run->control, KEEL_SIM_CHAOS_CANCEL_DELIVERED, task->id, 0); }
    if (keel_systemstack_call(chaos_native_call, task) != task || canary != expected_canary || keel_coro_current_stack_limit() != limit) {
        keel_sim_chaos_observe(&run->control, KEEL_SIM_CHAOS_DMA_OR_STACK_VIOLATION, task->id, 1); }
    ++run->children_done; return 0;
}
static int64_t chaos_parent_body(void* arg) { ChaosRun* run = arg;
    keel_task_scope_guard_t guard; CHECK(keel_task_scope_guard_enter_local(&guard, run->scheduler, 0)); ChaosTask children[chaos_children];
    for (size_t i = 0; i < chaos_children; ++i) { children[i] = (ChaosTask){run, i + 1, i == 0};
        CHECK(keel_task_scope_guard_spawn(&guard, chaos_child, &children[i]) == KEEL_SPAWN_OK); }
    while (!run->scope_waiting) keel_coro_yield();
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "drain chaos TaskScope during unwind"); return 0;
}
static void chaos_parent(void* arg) { ChaosRun* run = arg;
    keel_trap_info_t trap = {0}; CHECK(!keel_rt_isolate_call(chaos_parent_body, arg, NULL, NULL, NULL, &trap) && trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC);
    if (run->children_done != chaos_children || keel_cleanup_top())
        keel_sim_chaos_observe(&run->control, KEEL_SIM_CHAOS_CLEANUP_MISMATCH, 0, run->children_done);
    keel_sim_chaos_observe(&run->control, KEEL_SIM_CHAOS_TRAP_ISOLATED, 0, trap.kind);
}
typedef struct { uint64_t (*events)[3]; size_t count, capacity; uint64_t totals[7]; } ChaosReplay;
static void save_chaos_event(void* arg, uint64_t event, uint64_t subject, uint64_t detail) {
    ChaosReplay* replay = arg; if (replay->count == replay->capacity) { replay->capacity *= 2;
        replay->events = realloc(replay->events, replay->capacity * sizeof(*replay->events)); CHECK(replay->events); }
    uint64_t* row = replay->events[replay->count++]; row[0] = event; row[1] = subject; row[2] = detail;
}
static ChaosReplay run_chaos_seed(uint64_t seed) {
    ChaosRun run = {0}; ChaosReplay replay = {0}; replay.capacity = 256; replay.events = malloc(replay.capacity * sizeof(*replay.events));
    CHECK(replay.events); keel_mutex_init(&run.lock); keel_sim_chaos_init(&run.control, seed); run.control.on_event = save_chaos_event;
    run.control.on_event_arg = &replay; run.control.yield_jitter_ppm = 350000; run.control.cancel_ppm = 400000; run.control.quota_trap_ppm = 250000;
    run.control.budget_trap_ppm = 200000; run.control.lock_contention_ppm = 650000; run.scheduler = keel_local_sched_create(0);
    CHECK(keel_sim_chaos_attach(run.scheduler, &run.control) && SPAWNED(local, run.scheduler, chaos_parent, &run)); CHECK(IDLE(local, run.scheduler, 5));
    check_drained(keel_local_sched_stats(run.scheduler), 1 + chaos_children); if (atomic_load_explicit(&run.lock.locked, memory_order_seq_cst) ||
        atomic_load_explicit(&run.lock.poisoned, memory_order_seq_cst) || run.lock.cleanup.armed) {
        keel_sim_chaos_observe(&run.control, KEEL_SIM_CHAOS_DIRTY_LOCK, 0, 0); }
    CHECK(run.lock_acquisitions == chaos_children && !run.control.leaked_tasks && !run.control.dirty_locks && !run.control.cleanup_mismatches &&
                !run.control.dma_or_stack_violations && run.control.cancels_delivered > 0 && run.control.traps_isolated == 1 + run.quota_traps + run.budget_traps);
    keel_local_sched_destroy(run.scheduler); const uint64_t totals[] = {keel_sim_chaos_replay_hash(&run.control), run.control.dispatches,
        run.control.cancels_delivered, run.random_cancels, run.quota_traps, run.budget_traps, run.lock_contentions};
    memcpy(replay.totals, totals, sizeof(totals)); return replay;
}

static void test_sim_chaos_replay(void) {
    uint64_t coverage[4] = {0};
    for (uint64_t seed = 1; seed <= 200; ++seed) { const ChaosReplay first = run_chaos_seed(seed);
        const ChaosReplay replay = run_chaos_seed(seed); bool matched = memcmp(first.totals, replay.totals, sizeof(first.totals)) == 0 && first.count == replay.count &&
                       memcmp(first.events, replay.events, first.count * sizeof(*first.events)) == 0;
        if (!matched) fprintf(stderr, "chaos replay diverged at seed %llu\n", (unsigned long long)seed);
        CHECK(matched);
        for (size_t i = 0; i < ARRAY_COUNT(coverage); ++i) coverage[i] += first.totals[i + 3];
        free(replay.events); free(first.events); }
    bool covered = true;
    for (size_t i = 0; i < ARRAY_COUNT(coverage); ++i) covered = covered && coverage[i] > 0;
    CHECK(covered);
}
static const uint64_t shrink_invariant = 71, shrink_site = 902, shrink_task = 7;
typedef struct { size_t calls, invalid, wrong_site; } ShrinkReplay;
static bool replay_shrink_workload(const keel_sim_decision_log_t* log, void* ctx, keel_sim_replay_outcome_t* outcome) {
    ShrinkReplay* stats = ctx; ++stats->calls; CHECK(log->transcript_hash == keel_sim_decision_log_hash(log)); keel_sim_universe_t universe;
    keel_sim_universe_init(&universe, 71, 0); keel_sim_spawn_node(&universe, NULL); const uint64_t peer = keel_sim_spawn_node(&universe, NULL).node_id;
    uint64_t steps = 0, lock = 0, quota = 0; bool cancelled = false, trigger = false, legal = true;
    for (size_t i = 0; i < log->count; ++i) { const keel_sim_decision_t d = log->decisions[i];
        switch (d.kind) {
        case KEEL_SIM_STEP_TASK: steps += d.value; break;
        case KEEL_SIM_INJECT_LOCK_CONTEND: lock = d.value; break;
        case KEEL_SIM_INJECT_QUOTA_TRAP:
            legal &= lock >= 2; quota = d.value; break;
        case KEEL_SIM_INJECT_CANCEL: cancelled = true; break;
        case KEEL_SIM_NODE_CRASH: keel_sim_crash_node(&universe, peer); break;
        case KEEL_SIM_NODE_REBOOT: legal &= keel_sim_reboot_node(&universe, peer); break;
        case KEEL_SIM_PAYLOAD_BYTES:
            trigger = memchr(d.payload, 0xa5, d.payload_len) != NULL; break;
        case KEEL_SIM_YIELD_JITTER:
        case KEEL_SIM_CLOCK_ADVANCE:
            break;
        default: legal = false; break; }
    }
    if (steps >= 4 && quota >= 3 && trigger) {
        *outcome = (keel_sim_replay_outcome_t){true, shrink_invariant, cancelled ? shrink_site : shrink_site + 1}; if (legal && !cancelled) ++stats->wrong_site;
    }
    if (!legal) ++stats->invalid;
    return legal;
}
static void push_chaos_decision(keel_sim_decision_log_t* log, uint32_t kind, uint64_t subject, uint64_t value) {
    CHECK(keel_sim_decision_log_push(log, (keel_sim_decision_t){kind, 0, subject, value, {0}}));
}
static bool replay_unstable(const keel_sim_decision_log_t* log, void* ctx, keel_sim_replay_outcome_t* outcome) {
    (void)log; size_t* calls = ctx; *outcome = (keel_sim_replay_outcome_t){true, shrink_invariant, shrink_site + (*calls)++}; return true;
}

static void test_decision_log_shrinking(void) {
    keel_sim_decision_log_t initial; keel_sim_decision_log_init(&initial);
    for (uint64_t i = 1; i <= 90; ++i) { push_chaos_decision(&initial, KEEL_SIM_STEP_TASK, shrink_task, 1);
        push_chaos_decision(&initial, KEEL_SIM_YIELD_JITTER, shrink_task, i); }
    for (uint64_t i = 1; i <= 14; ++i) push_chaos_decision(&initial, KEEL_SIM_CLOCK_ADVANCE, 0, i * 100);
    push_chaos_decision(&initial, KEEL_SIM_INJECT_LOCK_CONTEND, shrink_task, 200); push_chaos_decision(&initial, KEEL_SIM_INJECT_QUOTA_TRAP, shrink_task, 150);
    push_chaos_decision(&initial, KEEL_SIM_INJECT_CANCEL, shrink_task, 0); push_chaos_decision(&initial, KEEL_SIM_NODE_CRASH, 1, 0);
    push_chaos_decision(&initial, KEEL_SIM_NODE_REBOOT, 1, 0); CHECK(keel_sim_decision_log_push(&initial, (keel_sim_decision_t){KEEL_SIM_PAYLOAD_BYTES, 8, shrink_task, 0,
                                               {1, 2, 3, 4, 5, 0xa5, 6, 7}}) && initial.count == 200);
    CHECK(!keel_sim_decision_log_push(&initial, (keel_sim_decision_t){KEEL_SIM_STEP_TASK, 0, shrink_task, 0, {0}}) &&
                !keel_sim_decision_log_push(&initial, (keel_sim_decision_t){KEEL_SIM_PAYLOAD_BYTES, 17, shrink_task, 0, {0}}));
    const uint64_t initial_hash = initial.transcript_hash; keel_sim_shrink_result_t result = {0}; ShrinkReplay stats = {0};
    CHECK(keel_sim_shrink_decisions(&initial, replay_shrink_workload, &stats, shrink_invariant, shrink_site, &result) &&
                result.replay_verified && result.original_steps == 200 && result.shrunk_steps == 5 &&
                result.candidates_tested + 2 == stats.calls && stats.invalid && stats.wrong_site);
    const keel_sim_decision_log_t* log = &result.log; CHECK(initial.count == 200 && initial.transcript_hash == initial_hash &&
                result.transcript_hash == log->transcript_hash && log->decisions[0].kind == KEEL_SIM_STEP_TASK && log->decisions[0].value == 4 &&
                log->decisions[1].kind == KEEL_SIM_INJECT_LOCK_CONTEND && log->decisions[1].value == 2 &&
                log->decisions[2].kind == KEEL_SIM_INJECT_QUOTA_TRAP && log->decisions[2].value == 3 && log->decisions[3].kind == KEEL_SIM_INJECT_CANCEL &&
                log->decisions[4].kind == KEEL_SIM_PAYLOAD_BYTES && log->decisions[4].payload_len == 1 && log->decisions[4].payload[0] == 0xa5);
    for (size_t i = 0; i < 100; ++i) { keel_sim_replay_outcome_t outcome = {0};
        CHECK(replay_shrink_workload(log, &stats, &outcome) && outcome.failed && outcome.invariant_id == shrink_invariant && outcome.fail_site == shrink_site);
    }
    keel_sim_shrink_result_t repeated = {0}; CHECK(keel_sim_shrink_decisions(&initial, replay_shrink_workload, &stats, shrink_invariant, shrink_site, &repeated) &&
                repeated.transcript_hash == result.transcript_hash && repeated.candidates_tested == result.candidates_tested);
    size_t len = keel_sim_decision_log_format_json(log, NULL, 0); char* json = calloc(len + 1, 1); CHECK(json);
    CHECK(keel_sim_decision_log_format_json(log, json, len + 1) == len && strstr(json, "\"schema_version\":1") != NULL && strstr(json, "\"build_id\":") != NULL &&
                strstr(json, "\"hash_verified\":true") != NULL && strstr(json, "\"payload_hex\":\"a5\"") != NULL);
    free(json); printf("DST: %zu -> %zu steps, %zu candidates, hash=%016llx, exact replay=100/100\n",
                result.original_steps, result.shrunk_steps, result.candidates_tested, (unsigned long long)result.transcript_hash);
    keel_sim_decision_log_t tampered = initial; tampered.decisions[0].value = 2; size_t calls = stats.calls;
    CHECK(!keel_sim_shrink_decisions(&tampered, replay_shrink_workload, &stats, shrink_invariant, shrink_site, &repeated) && stats.calls == calls);
    for (size_t i = tampered.count; i < KEEL_SIM_DECISION_LOG_CAP; ++i)
        CHECK(keel_sim_decision_log_push(&tampered, (keel_sim_decision_t){KEEL_SIM_CLOCK_ADVANCE, 0, 0, 1, {0}}));
    CHECK(!keel_sim_decision_log_push(&tampered, (keel_sim_decision_t){KEEL_SIM_CLOCK_ADVANCE, 0, 0, 1, {0}}) &&
                tampered.count == KEEL_SIM_DECISION_LOG_CAP && tampered.dropped_count == 1);
    tampered.transcript_hash = keel_sim_decision_log_hash(&tampered);
    CHECK(!keel_sim_shrink_decisions(&tampered, replay_shrink_workload, &stats, shrink_invariant, shrink_site, &repeated) && stats.calls == calls);
    CHECK(!keel_sim_shrink_decisions(&initial, replay_shrink_workload, &stats, shrink_invariant + 1, shrink_site, &repeated) &&
                stats.calls == calls + 1 && !repeated.replay_verified);
    keel_sim_decision_log_init(&tampered); size_t unstable_calls = 0;
    CHECK(!keel_sim_shrink_decisions(&tampered, replay_unstable, &unstable_calls, shrink_invariant, shrink_site, &repeated) &&
                unstable_calls == 2 && !repeated.replay_verified);
}
static bool replay_cancel_then_step(const keel_sim_decision_log_t* log, void* ctx, keel_sim_replay_outcome_t* outcome) {
    (void)ctx;
    if (!log->count || log->count > 2) return false;
    const keel_sim_decision_t step = log->decisions[log->count - 1];
    if (step.kind != KEEL_SIM_STEP_TASK || step.subject != shrink_task) return false;
    const bool cancelled = log->count == 2 && log->decisions[0].kind == KEEL_SIM_INJECT_CANCEL;
    *outcome = (keel_sim_replay_outcome_t){cancelled || step.value == 1, shrink_invariant, shrink_site}; return true;
}

static void test_shrink_revisits_faults_after_reducing_steps(void) {
    keel_sim_decision_log_t initial = {0}; keel_sim_decision_log_init(&initial);
    CHECK(keel_sim_decision_log_push(&initial, (keel_sim_decision_t){KEEL_SIM_INJECT_CANCEL, 0, shrink_task, 0, {0}}) &&
                keel_sim_decision_log_push(&initial, (keel_sim_decision_t){KEEL_SIM_STEP_TASK, 0, shrink_task, 2, {0}}));
    keel_sim_shrink_result_t result = {0}; CHECK(keel_sim_shrink_decisions(&initial, replay_cancel_then_step, NULL, shrink_invariant, shrink_site, &result) &&
                result.replay_verified && result.log.count == 1 && result.log.decisions[0].kind == KEEL_SIM_STEP_TASK && result.log.decisions[0].value == 1);
}


typedef struct {
    keel_vscope_t* scope;
    const char* code;
    const char* message;
    uint32_t site;
    bool fail_fast;
    bool done;
} ScopeErrorChild;

static int record_scope_error_child(keel_cancel_state_t* cancel, void* arg, int64_t* out) {
    (void)cancel;
    (void)out;
    ScopeErrorChild* child = arg;
    keel_coro_yield();
    keel_cold_err_t err = keel_cold_err_new(child->code, child->message, child->site);
    CHECK(err != 0);
    keel_vthread_scope_record_error((int64_t)(intptr_t)child->scope, err, child->fail_fast);
    child->done = true;
    return 0;
}

typedef struct {
    keel_local_sched_t* local;
    ScopeErrorChild child;
} GuardUnwindErrorCtx;

static int64_t guard_unwind_with_unclaimed_errors(void* arg) {
    GuardUnwindErrorCtx* ctx = arg;
    keel_task_scope_guard_t guard;
    CHECK(keel_task_scope_guard_enter_local(&guard, ctx->local, 0));
    ctx->child = (ScopeErrorChild){guard.scope, "UNWIND_CHILD", "child error before trap", 10, false, false};
    CHECK(keel_task_scope_guard_spawn(&guard, record_scope_error_child, &ctx->child) == KEEL_SPAWN_OK);
    keel_cold_err_t direct = keel_cold_err_new("UNWIND_DIRECT", "direct error before trap", 11);
    CHECK(direct != 0);
    keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, direct, false);
    keel_coro_yield();
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "unwind guard with unclaimed cold errors");
    return 0;
}

static keel_cold_err_t acquire_cold_oom_sentinel(void) {
    keel_cold_err_test_fail_alloc(0);
    keel_cold_err_t oom = keel_cold_err_new("OOM_PROBE", "force sentinel", 0);
    keel_cold_err_test_fail_alloc(-1);
    CHECK(oom != 0 && strcmp(keel_cold_err_code(oom), "OUT_OF_MEMORY") == 0);
    return oom;
}

static void run_task_scope_cold_error_release_cases(void* arg) {
    keel_local_sched_t* local = arg;
    const int64_t baseline = keel_cold_err_live_count();
    const keel_cold_err_t oom = acquire_cold_oom_sentinel();
    CHECK(keel_cold_err_live_count() == baseline);

    /* 1. Guard with a single unclaimed cold error (normal cleanup). */
    {
        keel_task_scope_guard_t guard;
        CHECK(keel_task_scope_guard_enter_local(&guard, local, 0));
        keel_cold_err_t err = keel_cold_err_new("GUARD_SINGLE", "single unclaimed error", 1);
        CHECK(err != 0 && keel_cold_err_live_count() == baseline + 1);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err, false);
        CHECK(keel_task_scope_guard_leave(&guard, KEEL_CLEANUP_NORMAL) == 1);
        CHECK(guard.scope == NULL && keel_cold_err_live_count() == baseline);
    }

    /* 2. Guard with multiple unclaimed errors and fail-fast child drain. */
    {
        keel_task_scope_guard_t guard;
        CHECK(keel_task_scope_guard_enter_local(&guard, local, 0));
        ScopeErrorChild child = {guard.scope, "GUARD_CHILD_FF", "fail-fast child error", 2, true, false};
        CHECK(keel_task_scope_guard_spawn(&guard, record_scope_error_child, &child) == KEEL_SPAWN_OK);
        keel_cold_err_t err1 = keel_cold_err_new("GUARD_MULTI_1", "first unclaimed error", 3);
        keel_cold_err_t err2 = keel_cold_err_new("GUARD_MULTI_2", "second unclaimed error", 4);
        CHECK(err1 != 0 && err2 != 0);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err1, false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err2, false);
        CHECK(keel_task_scope_guard_leave(&guard, KEEL_CLEANUP_NORMAL) == 1);
        CHECK(child.done && guard.scope == NULL && keel_cold_err_live_count() == baseline);
    }

    /* 3. Abnormal cleanup reason: explicit trap leave and isolated unwind. */
    {
        keel_task_scope_guard_t guard;
        CHECK(keel_task_scope_guard_enter_local(&guard, local, 0));
        keel_cold_err_t err1 = keel_cold_err_new("ABNORMAL_1", "abnormal leave first", 5);
        keel_cold_err_t err2 = keel_cold_err_new("ABNORMAL_2", "abnormal leave second", 6);
        CHECK(err1 != 0 && err2 != 0 && keel_cold_err_live_count() == baseline + 2);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err1, false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err2, false);
        CHECK(keel_task_scope_guard_leave(&guard, KEEL_CLEANUP_TRAP) == 1);
        CHECK(guard.scope == NULL && keel_cold_err_live_count() == baseline);

        GuardUnwindErrorCtx unwind_ctx = {.local = local};
        keel_trap_info_t trap = {0};
        CHECK(!keel_rt_isolate_call(guard_unwind_with_unclaimed_errors, &unwind_ctx, NULL, NULL, NULL, &trap));
        CHECK(trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && unwind_ctx.child.done);
        CHECK(keel_cold_err_live_count() == baseline);
    }

    /* 4. Normal errors combined with KOVA_COLD_OOM sentinel, plus OOM-only. */
    {
        keel_task_scope_guard_t guard;
        CHECK(keel_task_scope_guard_enter_local(&guard, local, 0));
        keel_cold_err_t err1 = keel_cold_err_new("MIX_1", "before oom", 7);
        keel_cold_err_t err2 = keel_cold_err_new("MIX_2", "after oom", 8);
        CHECK(err1 != 0 && err2 != 0 && keel_cold_err_live_count() == baseline + 2);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err1, false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, oom, false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err2, false);
        CHECK(keel_task_scope_guard_leave(&guard, KEEL_CLEANUP_NORMAL) == 1);
        CHECK(guard.scope == NULL && keel_cold_err_live_count() == baseline);
        CHECK(strcmp(keel_cold_err_code(oom), "OUT_OF_MEMORY") == 0);

        CHECK(keel_task_scope_guard_enter_local(&guard, local, 0));
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, oom, true);
        CHECK(keel_task_scope_guard_leave(&guard, KEEL_CLEANUP_TRAP) == 1);
        CHECK(guard.scope == NULL && keel_cold_err_live_count() == baseline);
        CHECK(strcmp(keel_cold_err_code(oom), "OUT_OF_MEMORY") == 0);
    }

    /* 5. Explicit scope_join_error transfers ownership before destroy/leave. */
    {
        keel_task_scope_guard_t guard;
        CHECK(keel_task_scope_guard_enter_local(&guard, local, 0));
        keel_cold_err_t err1 = keel_cold_err_new("CLAIMED_1", "claimed first", 9);
        keel_cold_err_t err2 = keel_cold_err_new("CLAIMED_2", "claimed second", 10);
        CHECK(err1 != 0 && err2 != 0);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err1, false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err2, false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, oom, false);
        keel_cold_err_t claimed = keel_vthread_scope_join_error((int64_t)(intptr_t)guard.scope);
        CHECK(claimed != 0 && keel_cold_err_live_count() == baseline + 1);
        CHECK(keel_task_scope_guard_leave(&guard, KEEL_CLEANUP_NORMAL) == 1);
        CHECK(guard.scope == NULL && keel_cold_err_live_count() == baseline + 1);
        CHECK(keel_cold_err_cause_count(claimed) == 3);
        CHECK(keel_cold_err_has_code(claimed, "CLAIMED_1"));
        CHECK(keel_cold_err_has_code(claimed, "CLAIMED_2"));
        CHECK(keel_cold_err_has_code(claimed, "OUT_OF_MEMORY"));
        keel_cold_err_free(claimed);
        CHECK(keel_cold_err_live_count() == baseline);

        keel_vscope_t* raw_claimed_scope = keel_vscope_create_local(local, NULL, 0);
        CHECK(raw_claimed_scope != NULL);
        keel_cold_err_t raw_err = keel_cold_err_new("RAW_SINGLE", "raw claimed error", 11);
        CHECK(raw_err != 0);
        keel_vthread_scope_record_error((int64_t)(intptr_t)raw_claimed_scope, raw_err, false);
        keel_cold_err_t raw_claimed = keel_vthread_scope_join_error((int64_t)(intptr_t)raw_claimed_scope);
        keel_vscope_destroy(raw_claimed_scope);
        CHECK(raw_claimed == raw_err && keel_cold_err_live_count() == baseline + 1);
        CHECK(strcmp(keel_cold_err_code(raw_claimed), "RAW_SINGLE") == 0);
        keel_cold_err_free(raw_claimed);
        CHECK(keel_cold_err_live_count() == baseline);

        keel_vscope_t* raw_unclaimed_scope = keel_vscope_create_local(local, NULL, 0);
        CHECK(raw_unclaimed_scope != NULL);
        keel_vthread_scope_record_error((int64_t)(intptr_t)raw_unclaimed_scope,
                                        keel_cold_err_new("RAW_DROP_1", "raw dropped first", 12), false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)raw_unclaimed_scope, oom, false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)raw_unclaimed_scope,
                                        keel_cold_err_new("RAW_DROP_2", "raw dropped second", 13), false);
        keel_vscope_destroy(raw_unclaimed_scope);
        CHECK(keel_cold_err_live_count() == baseline);
    }

    /* 6. Supervisor with empty error chain destroys cleanly. */
    {
        keel_vsupervisor_t* sup = keel_vsupervisor_create_local(local, 4);
        CHECK(sup != NULL);
        keel_vsupervisor_destroy(sup);
        CHECK(keel_cold_err_live_count() == baseline);
    }

    /* 7. Batch create/destroy cycles return live count to baseline. */
    for (unsigned round = 0; round < 64; ++round) {
        keel_task_scope_guard_t guard;
        CHECK(keel_task_scope_guard_enter_local(&guard, local, 0));
        unsigned count = (round % 3u) + 1u;
        for (unsigned j = 0; j < count; ++j) {
            keel_cold_err_t err = keel_cold_err_new("BATCH_ERR", "batch unclaimed error", round * 4u + j);
            CHECK(err != 0);
            keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, err, j == 0 && (round % 2u) == 0);
        }
        if ((round % 4u) == 0) {
            keel_vthread_scope_record_error((int64_t)(intptr_t)guard.scope, oom, false);
        }
        keel_cleanup_reason_t reason = (round % 2u) == 0 ? KEEL_CLEANUP_NORMAL : KEEL_CLEANUP_TRAP;
        CHECK(keel_task_scope_guard_leave(&guard, reason) == 1);
        CHECK(guard.scope == NULL);

        keel_vscope_t* scope = keel_vscope_create_local(local, NULL, 0);
        CHECK(scope != NULL);
        keel_vthread_scope_record_error((int64_t)(intptr_t)scope,
                                        keel_cold_err_new("BATCH_RAW_1", "batch raw 1", round), false);
        keel_vthread_scope_record_error((int64_t)(intptr_t)scope,
                                        keel_cold_err_new("BATCH_RAW_2", "batch raw 2", round), false);
        keel_vscope_destroy(scope);
    }
    CHECK(keel_cold_err_live_count() == baseline);
    CHECK(strcmp(keel_cold_err_code(oom), "OUT_OF_MEMORY") == 0);
}

static void test_task_scope_cold_error_release(void) {
    keel_local_sched_t* local = keel_local_sched_create(0);
    CHECK(local != NULL);
    SPAWN(local, local, run_task_scope_cold_error_release_cases, local);
    CHECK(IDLE(local, local, 10));
    keel_local_sched_destroy(local);
}


typedef struct {
    keel_ws_sched_t* ws;
    keel_local_sched_t* local;
    uint32_t site_id;
    TEST_ATOMIC(bool) done;
} CarrierObsNoteCtx;

static void* obs_systemstack_noop(void* arg) {
    return arg;
}

static void carrier_obs_note_task(void* arg) {
    CarrierObsNoteCtx* ctx = arg;
    keel_async_frame_hdr_t parent = {0};
    parent.suspend_point = 202u;
    keel_async_frame_hdr_t child = {0};
    child.parent = &parent;
    child.suspend_point = 101u;

    keel_sched_obs_note_wait(KEEL_OBS_WAIT_IO, UINT64_C(0x1234), 7u, ctx->site_id, UINT64_C(0x9999), &child);
    keel_sched_obs_worker_t* obs = NULL;
    if (ctx->ws) {
        int64_t idx = keel_vthread_worker_index();
        CHECK(idx >= 0 && (size_t)idx < keel_ws_sched_num_workers(ctx->ws));
        obs = keel_ws_sched_obs_worker(ctx->ws, (size_t)idx);
    } else {
        obs = keel_local_sched_obs_worker(ctx->local);
    }
    CHECK(obs != NULL);
    keel_sched_obs_summary_t summary = keel_sched_obs_summary(obs, 0, 0, 0);
    CHECK(summary.last_site_id == ctx->site_id);
    CHECK(keel_sched_obs_systemstack_call(obs_systemstack_noop, ctx) == ctx);
    STORE(&ctx->done, true, RELEASE);
}

static void raw_carrier_missing_obs_task(void* arg) {
    TEST_ATOMIC(bool)* ran = arg;
    keel_sched_obs_note_wait(KEEL_OBS_WAIT_PARKED, 1u, 1u, 777u, 0u, NULL);
    STORE(ran, true, RELEASE);
}

static void test_carrier_thread_obs_note_wait(void) {
    /* Missing observation context on an ordinary thread must not crash. */
    keel_sched_obs_note_wait(KEEL_OBS_WAIT_PARKED, 1u, 1u, 777u, 0u, NULL);

    /* Missing scheduler observation context on a raw carrier must not crash. */
    TEST_ATOMIC(bool) raw_ran = false;
    keel_exec_rec_t* raw_rec = keel_exec_create(raw_carrier_missing_obs_task, &raw_ran, NULL, NULL);
    CHECK(raw_rec != NULL);
    keel_machine_ctx_t machine = {0};
    CHECK(keel_exec_dispatch(raw_rec, &machine));
    CHECK(LOAD(raw_ran, ACQUIRE));
    keel_exec_dispose(raw_rec);

    /* Work-stealing carrier OS thread falls back to dispatch_obs_running. */
    keel_ws_sched_t* ws = create_ws(2, 0);
    CarrierObsNoteCtx ws_ctx = {.ws = ws, .local = NULL, .site_id = 4242u, .done = false};
    SPAWN(ws, ws, carrier_obs_note_task, &ws_ctx);
    CHECK(IDLE(ws, ws, 10));
    CHECK(LOAD(ws_ctx.done, ACQUIRE));
    DRAINED_DESTROY(ws, ws, 1);

    /* Local scheduler carrier OS thread also records last_site_id cleanly. */
    keel_local_sched_t* local = keel_local_sched_create(0);
    CHECK(local != NULL);
    CarrierObsNoteCtx local_ctx = {.ws = NULL, .local = local, .site_id = 5151u, .done = false};
    SPAWN(local, local, carrier_obs_note_task, &local_ctx);
    CHECK(IDLE(local, local, 10));
    CHECK(LOAD(local_ctx.done, ACQUIRE));
    keel_local_sched_destroy(local);
}

typedef struct {
    keel_ws_sched_t* ws;
    uint32_t task_idx;
    TEST_ATOMIC(uint64_t)* completed;
} ShortReschedTask;

static void short_resched_task(void* arg) {
    ShortReschedTask* t = arg;
    const size_t workers = keel_ws_sched_num_workers(t->ws);
    for (uint32_t step = 0; step < 4u; ++step) {
        int64_t w = keel_vthread_worker_index();
        CHECK(w >= 0 && (size_t)w < workers);
        keel_sched_obs_note_wait(KEEL_OBS_WAIT_PARKED, t->task_idx + 1u, step + 1u,
                                 1000u + (t->task_idx & 0xffu), 0u, NULL);
        keel_coro_yield();
    }
    int64_t final_w = keel_vthread_worker_index();
    CHECK(final_w >= 0 && (size_t)final_w < workers);
    INCREMENT(t->completed, RELAXED);
}

typedef struct {
    keel_ws_sched_t* ws;
    keel_carrier_waker_t waker;
    TEST_ATOMIC(bool) waker_ready;
    TEST_ATOMIC(uint64_t)* completed;
} ShortParkPair;

static void short_park_waiter(void* arg) {
    ShortParkPair* pair = arg;
    const size_t workers = keel_ws_sched_num_workers(pair->ws);
    int64_t w = keel_vthread_worker_index();
    CHECK(w >= 0 && (size_t)w < workers);
    keel_carrier_waker_t waker = arm_waker();
    keel_waker_retain(waker);
    pair->waker = waker;
    STORE(&pair->waker_ready, true, RELEASE);
    keel_sched_obs_note_wait(KEEL_OBS_WAIT_PARKED, 2u, 1u, 2001u, 0u, NULL);
    CHECK(keel_coro_park_with_waker(waker, after_seconds(10)));
    drop_waker(waker);
    int64_t resumed_w = keel_vthread_worker_index();
    CHECK(resumed_w >= 0 && (size_t)resumed_w < workers);
    INCREMENT(pair->completed, RELAXED);
}

static void short_park_waker(void* arg) {
    ShortParkPair* pair = arg;
    while (!LOAD(pair->waker_ready, ACQUIRE)) keel_coro_yield();
    keel_waker_wake(pair->waker);
    keel_waker_release(pair->waker);
    INCREMENT(pair->completed, RELAXED);
}

static void test_short_tasks_cross_worker_reschedule(void) {
    enum { ws_workers = 4, yield_batches = 4, yield_batch_size = 64, park_pairs = 32 };
    keel_ws_sched_t* ws = create_ws(ws_workers, 0);
    TEST_ATOMIC(uint64_t) completed = 0;

    for (uint32_t batch = 0; batch < yield_batches; ++batch) {
        ShortReschedTask tasks[yield_batch_size];
        for (size_t i = 0; i < yield_batch_size; ++i) {
            tasks[i] = (ShortReschedTask){
                .ws = ws,
                .task_idx = batch * yield_batch_size + (uint32_t)i,
                .completed = &completed,
            };
            SPAWN(ws, ws, short_resched_task, &tasks[i]);
        }
        CHECK(IDLE(ws, ws, 30));
    }
    CHECK(LOAD(completed, ACQUIRE) == yield_batches * yield_batch_size);

    ShortParkPair pairs[park_pairs];
    memset(pairs, 0, sizeof(pairs));
    for (size_t i = 0; i < park_pairs; ++i) {
        pairs[i].ws = ws;
        pairs[i].completed = &completed;
        SPAWN(ws, ws, short_park_waiter, &pairs[i]);
        SPAWN(ws, ws, short_park_waker, &pairs[i]);
    }
    CHECK(IDLE(ws, ws, 30));
    const uint64_t total_tasks = yield_batches * yield_batch_size + park_pairs * 2;
    CHECK(LOAD(completed, ACQUIRE) == total_tasks);
    DRAINED_DESTROY(ws, ws, total_tasks);
}

extern bool keel_obs_task_request_get(int64_t address);
extern int64_t keel_obs_task_request_push(int64_t address);
extern int64_t keel_task_log_fields_push(int64_t address, int64_t count);
extern int64_t keel_task_log_fields_count(void);
extern void keel_task_log_fields_read(int64_t address, int64_t count);

static void test_null_task_local_and_scope_handles(void) {
    const int64_t key = keel_task_local_create();
    keel_str_t out = {0};

    /* Null input/output addresses and zero bindings must fail safely without dereferencing 0. */
    CHECK(keel_task_local_push(key, 0) == 0);
    CHECK(keel_task_local_push(1, 0) == 0);
    CHECK(keel_task_local_push(5, 0) == 0);
    CHECK(keel_obs_task_request_push(0) == 0);
    CHECK(!keel_task_local_get(key, 0));
    CHECK(!keel_task_local_get(key, (int64_t)(uintptr_t)&out));
    CHECK(!keel_obs_task_request_get(0));
    keel_task_local_pop(0);

    /* With a valid binding active, zero-address get and zero-binding pop must not disturb it. */
    keel_str_t value = {0};
    keel_str_value_copy(&value, (const uint8_t*)"val", 3, 0);
    const int64_t binding = keel_task_local_push(key, (int64_t)(uintptr_t)&value);
    CHECK(binding != 0);
    CHECK(!keel_task_local_get(key, 0));
    keel_task_local_pop(0);
    CHECK(keel_task_local_get(key, (int64_t)(uintptr_t)&out));
    CHECK(keel_str_len(out) == 3 && memcmp(keel_str_data(&out), "val", 3) == 0);
    keel_task_local_pop(binding);
    CHECK(!keel_task_local_get(key, (int64_t)(uintptr_t)&out));

    /* Task-local log fields: null address with positive count fails; null read is a no-op. */
    CHECK(keel_task_log_fields_push(0, 1) == 0);
    CHECK(keel_task_log_fields_count() == 0);
    keel_task_log_fields_read(0, 0);
    keel_task_log_fields_read(0, 1);

    /* Empty log field snapshot (count == 0, address == 0) remains valid and poppable. */
    const int64_t empty_fields = keel_task_log_fields_push(0, 0);
    CHECK(empty_fields != 0);
    CHECK(keel_task_log_fields_count() == 0);
    keel_task_log_fields_read(0, 0);
    keel_task_local_pop(empty_fields);

    /* Null task scope group handles return failure sentinels without touching offsets. */
    keel_task_scope_group_init(NULL, NULL, 0);
    CHECK(keel_task_scope_spawn(NULL, NULL, NULL) == -1);
    CHECK(keel_task_scope_join_all(NULL) == -1);
    size_t winner_idx = 77u;
    int64_t winner_val = 99;
    CHECK(keel_task_scope_race(NULL, NULL, NULL) == -1);
    CHECK(keel_task_scope_race(NULL, &winner_idx, &winner_val) == -1);
    CHECK(winner_idx == 77u && winner_val == 99);
}

int main(void) {
    void (*const tests[])(void) = {
        test_null_task_local_and_scope_handles,
        test_carrier_thread_obs_note_wait, test_short_tasks_cross_worker_reschedule,
        test_carrier_scope_reuse,
        test_task_scope_cold_error_release,
        test_sim_chaos_replay, test_decision_log_shrinking, test_shrink_revisits_faults_after_reducing_steps,
        test_raw_carrier_smoke, test_wait_arbitration, test_scheduler_deadlines,
        test_deadline_not_starved_by_yield,
        test_park_stress, test_work_stealing_and_stack_churn, test_local_affinity, test_os_manager,
        test_worker_idle_sleep, test_ws_pingpong_wake_stress, test_wake_vs_destroy, test_run_next_fairness,
    };
    for (size_t i = 0; i < ARRAY_COUNT(tests); ++i) tests[i]();
}
