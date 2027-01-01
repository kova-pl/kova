/* Standalone C99 port of tests/test_rt_sync.cpp. Check IDs are C++ source
 * lines, including the callers of check_abi_select. ID 0 is C harness setup.
 * The native unwind callback uses longjmp, then checks the cleaned guard.
 *
 * clang -std=c99 -Wall -Wextra -Werror -pedantic-errors -Iinclude -pthread \
 *   tests/rt_c99/test_rt_sync.c build/macos-arm64-release/libkova_rt.a \
 *   -o /tmp/keel-test-rt-sync && /tmp/keel-test-rt-sync
 */
#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#elif !defined(_WIN32)
#define _DEFAULT_SOURCE
#endif
/* The runtime headers expose C11 types and inline operations as part of the
 * native ABI. Keep those definitions intact when compiling the test as C99. */
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_test.h"
#include "kova/runtime/rt_types.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if !defined(_WIN32)
#include <errno.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#endif
#define ARRAY_COUNT(array) (sizeof(array) / sizeof((array)[0]))
/* Keep the same memory orders in MSVC C11 and strict C99 builds. */
#if defined(_MSC_VER) && !defined(__clang__)
#define TEST_ATOMIC(type) _Atomic(type)
#define TEST_ACQUIRE memory_order_acquire
#define TEST_RELEASE memory_order_release
#define TEST_RELAXED memory_order_relaxed
#define TEST_ACQ_REL memory_order_acq_rel
#define TEST_SEQ_CST memory_order_seq_cst
#define test_init(ptr, value) atomic_init((ptr), (value))
#define test_load_explicit(ptr, order) (atomic_load_explicit((ptr), (order)))
#define test_store_explicit(ptr, value, order) atomic_store_explicit((ptr), (value), (order))
#define test_fetch_add_explicit(ptr, value, order) (atomic_fetch_add_explicit((ptr), (value), (order)))
#define test_fetch_sub_explicit(ptr, value, order) (atomic_fetch_sub_explicit((ptr), (value), (order)))
#else
#define TEST_ATOMIC(type) type
#define TEST_ACQUIRE __ATOMIC_ACQUIRE
#define TEST_RELEASE __ATOMIC_RELEASE
#define TEST_RELAXED __ATOMIC_RELAXED
#define TEST_ACQ_REL __ATOMIC_ACQ_REL
#define TEST_SEQ_CST __ATOMIC_SEQ_CST
#define test_init(ptr, value) (*(ptr) = (value))
#define test_load_explicit(ptr, order) __atomic_load_n((ptr), (order))
#define test_store_explicit(ptr, value, order) __atomic_store_n((ptr), (value), (order))
#define test_fetch_add_explicit(ptr, value, order) __atomic_fetch_add((ptr), (value), (order))
#define test_fetch_sub_explicit(ptr, value, order) __atomic_fetch_sub((ptr), (value), (order))
#endif
#define test_load(ptr) test_load_explicit((ptr), TEST_SEQ_CST)
#define test_store(ptr, value) test_store_explicit((ptr), (value), TEST_SEQ_CST)
#define test_fetch_add(ptr, value) test_fetch_add_explicit((ptr), (value), TEST_SEQ_CST)
#define test_fetch_sub(ptr, value) test_fetch_sub_explicit((ptr), (value), TEST_SEQ_CST)
/* Shared stress cases and callbacks carry the same source line IDs as direct checks. */
#define CHECK(source_line, condition) do { \
    if (!(condition)) fail(source_line, __LINE__, #condition); \
} while (0)
#define CHECK_ABI(source_line, select, winner, status) \
    CHECK(source_line, keel_abi_select_wait(select) == (winner) && keel_abi_select_status(select) == (status))
static bool wait_for_event(keel_completion_t* event, int64_t deadline) {
    return keel_completion_wait(event, NULL, deadline) == KEEL_WAIT_OK;
}
#define PARK_COMPLETED(line, op, deadline) CHECK(line, keel_wait_op_park(op, (uint64_t)(deadline)) == KEEL_WAIT_COMPLETED)
#define WAIT_EVENT(line, event, deadline) CHECK(line, wait_for_event(event, deadline))
#define SPAWN_WS(line, scheduler, fn, arg) CHECK(line, keel_ws_sched_spawn(scheduler, fn, arg) == KEEL_SPAWN_OK)
#define SPAWN_LOCAL(line, scheduler, fn, arg) CHECK(line, keel_local_sched_spawn(scheduler, fn, arg) == KEEL_SPAWN_OK)
#define CHECK_RECV(line, channel, output, value) \
    CHECK(line, keel_mpmc_chan_try_recv(channel, &(output)) && (output) == (value))
/* Fixture declarations keep setup checks at the call site. */
#define CHANNEL(line, name, capacity) keel_mpmc_chan_t* name = keel_mpmc_chan_create(capacity); CHECK(line, name)
#define WS(line, name, workers) keel_ws_sched_t* name = keel_ws_sched_create(workers, 0); CHECK(line, name)
#define LOCAL(line, name, workers) keel_local_sched_t* name = keel_local_sched_create(workers); CHECK(line, name)
#define WAIT_OP(line, name) keel_wait_op_t name; CHECK(line, keel_wait_op_init(&name))
#define CANCELED_TOKEN(name) keel_cancel_state_t name; init_canceled(&name)
#define CANCEL_TOKEN(name, deadline) keel_cancel_state_t name; keel_cancel_init(&name, NULL, deadline)
#define WS_IDLE(line, ws, deadline) CHECK(line, keel_ws_sched_wait_idle(ws, deadline))
#define LOCAL_IDLE(line, local, deadline) CHECK(line, keel_local_sched_wait_idle(local, deadline))
#define TRY_SEND(line, channel, value) CHECK(line, keel_mpmc_chan_try_send(channel, value))
static void destroy_channels(keel_mpmc_chan_t* const* channels, size_t count) {
    for (size_t i = 0; i < count; ++i) keel_mpmc_chan_destroy(channels[i]);
}
#define DESTROY_CHANNELS(...) destroy_channels((keel_mpmc_chan_t*[]){__VA_ARGS__}, \
    ARRAY_COUNT(((keel_mpmc_chan_t*[]){__VA_ARGS__})))
static void fail(int source_line, int line, const char* condition) {
    fprintf(stderr, "test_rt_sync.c:%d (C++:%d): %s\n", line, source_line, condition);
    abort();
}
static keel_os_thread_t start_thread(keel_os_thread_fn_t fn, void* arg) {
    keel_os_thread_t thread;
    CHECK(0, keel_os_thread_start(&thread, fn, arg));
    return thread;
}
static void sleep_ms(unsigned ms) {
#if defined(_WIN32)
    Sleep(ms);
#else
    struct timespec remaining = {ms / 1000, (long)(ms % 1000) * 1000000L};
    while (nanosleep(&remaining, &remaining) != 0) CHECK(0, errno == EINTR);
#endif
}
/* Native test semaphore for arm/park ordering, independent of the Keel
 * synchronization primitives being exercised. */
typedef struct { keel_os_mutex_t mutex; keel_os_cond_t changed; unsigned permits; } TestSemaphore;
static void test_semaphore_init(TestSemaphore* latch) {
    CHECK(0, keel_os_mutex_init(&latch->mutex)); CHECK(0, keel_os_cond_init(&latch->changed));
    latch->permits = 0;
}
static void test_semaphore_destroy(TestSemaphore* latch) {
    keel_os_cond_destroy(&latch->changed); keel_os_mutex_destroy(&latch->mutex);
}
static void test_semaphore_post(TestSemaphore* latch) {
    keel_os_mutex_lock(&latch->mutex);
    ++latch->permits; keel_os_cond_signal(&latch->changed);
    keel_os_mutex_unlock(&latch->mutex);
}
static bool test_semaphore_wait(TestSemaphore* latch, uint64_t deadline) {
    keel_os_mutex_lock(&latch->mutex);
    while (latch->permits == 0 && keel_os_cond_wait(&latch->changed, &latch->mutex, deadline)) {
        /* A wake can leave another waiter holding the permit. */
    }
    const bool acquired = latch->permits != 0; latch->permits -= acquired;
    keel_os_mutex_unlock(&latch->mutex);
    return acquired;
}
static void trigger_cancel(void* arg) { keel_cancel_trigger(arg); }
static void init_canceled(keel_cancel_state_t* token) { keel_cancel_init(token, NULL, 0);
    keel_cancel_trigger(token); }
static void signal_completion(void* arg) { keel_completion_signal(arg); }
static void count_cancel(void* arg) { TEST_ATOMIC(int)* hits = arg;
    test_fetch_add(hits, 1); }

static void test_cancel_subscriptions(void) { keel_cancel_state_t root, branch, shield;
    keel_cancel_init(&root, NULL, 0); keel_cancel_init(&branch, &root, 0); keel_cancel_init_shielded(&shield, 0); keel_cancel_state_t leaves[40];
    keel_cancel_subscription_t* subscriptions[40]; TEST_ATOMIC(int) hits = 0;
    TEST_ATOMIC(int) legacy_hits = 0;
    keel_wait_node_t legacy[] = {{.waker = {&legacy_hits, count_cancel}}, {.waker = {&legacy_hits, count_cancel}}};
    for (size_t i = 0; i < ARRAY_COUNT(legacy); ++i) keel_wait_queue_push(&root.waiters, &legacy[i]);
    for (size_t i = 0; i < ARRAY_COUNT(leaves); ++i) {
        keel_cancel_init(&leaves[i], &branch, 0); subscriptions[i] = keel_cancel_subscribe(&leaves[i], count_cancel, &hits); CHECK(44, subscriptions[i] != NULL); }
    keel_cancel_unsubscribe(subscriptions[0]); keel_cancel_subscription_t* shield_subscription = keel_cancel_subscribe(&shield, count_cancel, &hits);
    keel_os_thread_t ancestor = start_thread(trigger_cancel, &root); keel_os_thread_t descendant = start_thread(trigger_cancel, &branch); keel_os_thread_join(ancestor);
    keel_os_thread_join(descendant); CHECK(52, test_load(&hits) == 39); CHECK(53, !keel_cancel_is_canceled(&shield)); keel_cancel_unsubscribe(shield_subscription);
    CHECK(3212, test_load(&legacy_hits) == 2 && !root.waiters.head && !root.waiters.tail && !root.waiters.count);
    CHECK(3213, legacy[0].woken && legacy[1].woken && !legacy[0].next && !legacy[1].next);
    for (size_t i = 1; i < ARRAY_COUNT(leaves); ++i) keel_cancel_unsubscribe(subscriptions[i]);
    CHECK(56, keel_cancel_subscribe(&leaves[0], count_cancel, &hits) == NULL && test_load(&hits) == 40); }
static const int64_t second = INT64_C(1000000000);
static int64_t after(int64_t ns) { return (int64_t)keel_monotonic_now_ns() + ns; }
static void announce_park(void* arg, keel_switch_stage_t stage) {
    if (stage == KEEL_SWITCH_BEFORE_PARK) keel_completion_signal(arg);
}
static void observe_park(keel_completion_t* event) { keel_carrier_set_switch_observer(event ? announce_park : NULL, event); }
#define SELECT_RECV(channel, output) \
    ((keel_select_arm_t){.kind = KEEL_SELECT_RECV, .as.recv = {(channel), (output)}})
#define SELECT_SEND(channel, value) \
    ((keel_select_arm_t){.kind = KEEL_SELECT_SEND, .as.send = {(channel), (value)}})
#define SELECT_CANCEL(token) ((keel_select_arm_t){.kind = KEEL_SELECT_CANCEL, .as.cancel = (token)})
#define SELECT_DEADLINE(deadline) ((keel_select_arm_t){.kind = KEEL_SELECT_DEADLINE, .as.deadline_ns = (deadline)})
#define SELECT_COMPLETION(event) ((keel_select_arm_t){.kind = KEEL_SELECT_COMPLETION, .as.completion = (event)})
#define ABI_RECV(channel) {KEEL_SELECT_RECV, (intptr_t)(channel), 0}
#define ABI_SEND(channel, value) {KEEL_SELECT_SEND, (intptr_t)(channel), (value)}

typedef struct { int producers, consumers, items;
    int timeout_seconds, create_line, send_line, receive_line, unique_line, totals_line, seen_line; bool cross_carrier, close_race;
} TransferCase;
typedef struct { const TransferCase* scenario;
    keel_mpmc_chan_t* channel; TEST_ATOMIC(unsigned)* seen;
    TEST_ATOMIC(int) producers_left, received, accepted; TEST_ATOMIC(int64_t) checksum;
    int64_t deadline; TEST_ATOMIC(keel_wait_status_t)* sent; TEST_ATOMIC(bool) start;
} TransferStress;
typedef struct { TransferStress* stress; int index; } TransferProducer;
static int64_t transfer_deadline(const TransferStress* stress) {
    return stress->scenario->cross_carrier ? after(15 * second) : stress->deadline; }
static void transfer_produce(void* arg) { TransferProducer* producer = arg;
    TransferStress* stress = producer->stress; const TransferCase* scenario = stress->scenario; const int count = scenario->items / scenario->producers;
    const int first = scenario->cross_carrier ? producer->index : producer->index * count; const int step = scenario->cross_carrier ? scenario->producers : 1;
    while (scenario->close_race && !test_load_explicit(&stress->start, TEST_ACQUIRE)) keel_wait_spin_yield();
    for (int i = 0; i < count; ++i) {
        const int value = first + i * step; keel_wait_status_t status = keel_mpmc_chan_send_wait(stress->channel, value, NULL, transfer_deadline(stress));
        if (scenario->close_race) {
            test_store_explicit(&stress->sent[value], status, TEST_RELAXED);
            if (status == KEEL_WAIT_OK) test_fetch_add_explicit(&stress->accepted, 1, TEST_RELAXED);
        } else {
            CHECK(scenario->send_line, status == KEEL_WAIT_OK); }
    }
    if (scenario->close_race) test_fetch_sub_explicit(&stress->producers_left, 1, TEST_ACQ_REL);
    else if (test_fetch_sub(&stress->producers_left, 1) == 1) keel_mpmc_chan_close(stress->channel);
}
static void transfer_consume(void* arg) { TransferStress* stress = arg;
    const TransferCase* scenario = stress->scenario;
    for (;;) {
        int64_t value; keel_wait_status_t status = keel_mpmc_chan_recv_wait(stress->channel, &value, NULL, transfer_deadline(stress));
        if (status == KEEL_SYNC_WAIT_CLOSED) return;
        CHECK(scenario->receive_line, status == KEEL_WAIT_OK && value >= 0 && value < scenario->items);
        CHECK(scenario->unique_line, test_fetch_add(&stress->seen[value], 1) == 0);
        if (scenario->close_race) test_fetch_add_explicit(&stress->received, 1, TEST_RELAXED);
        else {
            test_fetch_add(&stress->received, 1); test_fetch_add(&stress->checksum, value); }
    }
}
static void join_threads(keel_os_thread_t* threads, size_t count) {
    for (size_t i = 0; i < count; ++i) keel_os_thread_join(threads[i]);
}
static void close_after_sends(void* arg) { TransferStress* stress = arg;
    while (!test_load_explicit(&stress->start, TEST_ACQUIRE)) keel_wait_spin_yield();
    while (test_load_explicit(&stress->accepted, TEST_RELAXED) < 256 &&
          test_load_explicit(&stress->producers_left, TEST_ACQUIRE) != 0) keel_wait_spin_yield();
    keel_mpmc_chan_close(stress->channel); }
static void check_closed_transfer(TransferStress* stress) { CHECK(362, test_load(&stress->producers_left) == 0);
    CHECK(363, test_load(&stress->accepted) > 0); CHECK(364, test_load(&stress->received) == test_load(&stress->accepted)); int accepted = 0;
    for (int i = 0; i < stress->scenario->items; ++i) {
        const keel_wait_status_t status = test_load_explicit(&stress->sent[i], TEST_RELAXED);
        if (status == KEEL_WAIT_OK) {
            ++accepted; CHECK(371, test_load(&stress->seen[i]) == 1);
        } else if (status == KEEL_SYNC_WAIT_CLOSED) {
            CHECK(373, test_load(&stress->seen[i]) == 0);
        } else CHECK(375, false); }
    CHECK(378, accepted == test_load(&stress->accepted)); }
static void run_raw_transfer(TransferStress* stress, TransferProducer* args) { const TransferCase* scenario = stress->scenario;
    const size_t thread_count = (size_t)(scenario->producers + scenario->consumers);
    keel_os_thread_t* threads = malloc(thread_count * sizeof(*threads)); CHECK(0, threads);
    stress->deadline = after(scenario->timeout_seconds * second);
    for (int i = 0; i < scenario->producers; ++i) threads[i] = start_thread(transfer_produce, &args[i]);
    keel_os_thread_t closer = {0};
    if (scenario->close_race) closer = start_thread(close_after_sends, stress);
    for (int i = 0; i < scenario->consumers; ++i) {
        threads[scenario->producers + i] = start_thread(transfer_consume, stress); }
    if (scenario->close_race) {
        test_store_explicit(&stress->start, true, TEST_RELEASE); keel_os_thread_join(closer); }
    join_threads(threads, thread_count);
    free(threads); }
static void run_transfer(const TransferCase* scenario, size_t capacity) {
    const size_t sent_count = scenario->close_race ? (size_t)scenario->items : 1;
    TEST_ATOMIC(unsigned)* seen = malloc((size_t)scenario->items * sizeof(*seen));
    TEST_ATOMIC(keel_wait_status_t)* sent = malloc(sent_count * sizeof(*sent));
    TransferProducer* producers = malloc((size_t)scenario->producers * sizeof(*producers));
    CHECK(0, seen && sent && producers);
    for (int i = 0; i < scenario->items; ++i) test_init(&seen[i], 0);
    for (size_t i = 0; i < sent_count; ++i) test_init(&sent[i], 0);
    TransferStress stress = { .scenario = scenario, .channel = keel_mpmc_chan_create(capacity), .seen = seen, .sent = sent,
        .producers_left = scenario->producers, };
    CHECK(scenario->create_line, stress.channel);
    for (int i = 0; i < scenario->producers; ++i) producers[i] = (TransferProducer){&stress, i};
    keel_ws_sched_t* ws = NULL; keel_local_sched_t* local = NULL;
    if (scenario->cross_carrier) {
        ws = keel_ws_sched_create(4, 0); local = keel_local_sched_create(0); CHECK(114, ws && local); keel_os_thread_t threads[4];
        for (int i = 0; i < 2; ++i) {
            threads[2 * i] = start_thread(transfer_produce, &producers[i]); threads[2 * i + 1] = start_thread(transfer_consume, &stress);
            SPAWN_WS(122, ws, transfer_produce, &producers[2 + i]); SPAWN_WS(123, ws, transfer_consume, &stress);
            SPAWN_LOCAL(124, local, transfer_produce, &producers[4 + i]); }
        // A synchronous local consumer runs until close, which requires
        // every producer to return. Remote consumers drain the first wave.
        LOCAL_IDLE(127, local, after(20 * second));
        for (int i = 0; i < 2; ++i) SPAWN_LOCAL(125, local, transfer_consume, &stress);
        LOCAL_IDLE(127, local, after(20 * second)); join_threads(threads, ARRAY_COUNT(threads)); WS_IDLE(129, ws, after(20 * second));
    } else {
        run_raw_transfer(&stress, producers); }
    if (scenario->close_race) check_closed_transfer(&stress);
    else {
        const int64_t items = scenario->items;
        CHECK(scenario->totals_line, test_load(&stress.received) == items && test_load(&stress.checksum) == items * (items - 1) / 2);
        for (int i = 0; i < items; ++i) CHECK(scenario->seen_line, test_load(&seen[i]) == 1);
    }
    if (local) keel_local_sched_destroy(local);
    if (ws) keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(stress.channel);
    free(producers); free(sent); free(seen); }
/* Worker counts, total items, timeout in seconds, then source check lines. */
static const TransferCase cross_carrier = {6, 6, 6000, 0, 111, 90, 102, 103, 130, 132, true, false};
static const TransferCase vyukov = {4, 4, 120000, 30, 150, 157, 169, 170, 177, 179, false, false};
static const TransferCase bounded_capacity = {3, 3, 36000, 20, 267, 274, 286, 288, 295, 297, false, false};
static const TransferCase close_race = { .producers = 4, .consumers = 4, .items = 200000, .timeout_seconds = 20, .create_line = 317,
    .receive_line = 352, .unique_line = 354, .close_race = true, };
typedef struct { keel_mpmc_chan_t* channel;
    keel_completion_t* parked; int64_t value, expected; int assertion; bool receive;
    TEST_ATOMIC(bool) returned; TEST_ATOMIC(keel_wait_status_t) status;
} BlockingChannelOp;
static void run_blocking_channel_op(void* arg) { BlockingChannelOp* op = arg;
    if (op->parked) observe_park(op->parked);
    keel_wait_status_t status = op->receive
        ? keel_mpmc_chan_recv_wait(op->channel, &op->value, NULL, after(5 * second))
        : keel_mpmc_chan_send_wait(op->channel, op->value, NULL, after(5 * second));
    test_store(&op->status, status);
    if (op->parked) observe_park(NULL);
    if (op->assertion) CHECK(op->assertion, status == KEEL_WAIT_OK && (!op->receive || op->value == op->expected));
    test_store(&op->returned, true); }
static void test_mpmc_exact_capacity(void) { const size_t capacities[] = {1, 2, 3, 5, 7, 64};
    for (size_t c = 0; c < ARRAY_COUNT(capacities); ++c) {
        const size_t capacity = capacities[c]; CHANNEL(186, channel, capacity);
        for (size_t i = 0; i < capacity; ++i) TRY_SEND(188, channel, (int64_t)i);
        CHECK(191, !keel_mpmc_chan_try_send(channel, -1));
        for (size_t i = 0; i < capacity; ++i) {
            int64_t value = -1; CHECK_RECV(194, channel, value, (int64_t)i); }
        int64_t empty = -1; CHECK(198, !keel_mpmc_chan_try_recv(channel, &empty));
        for (size_t i = 0; i < capacity; ++i) TRY_SEND(201, channel, (int64_t)i);
        BlockingChannelOp send = {.channel = channel, .value = 999}; keel_os_thread_t blocked = start_thread(run_blocking_channel_op, &send); sleep_ms(20);
        CHECK(210, !test_load(&send.returned)); int64_t value = -1; CHECK_RECV(212, channel, value, 0); const int64_t wake_deadline = after(2 * second);
        while (!test_load(&send.returned) && keel_monotonic_now_ns() < (uint64_t)wake_deadline) keel_wait_spin_yield();
        CHECK(217, test_load(&send.returned) && test_load(&send.status) == KEEL_WAIT_OK); keel_os_thread_join(blocked);
        for (size_t i = 1; i < capacity; ++i) CHECK_RECV(220, channel, value, (int64_t)i);
        CHECK_RECV(223, channel, value, 999); keel_mpmc_chan_destroy(channel); }
}
static void test_mpmc_close_wakes_parked(void) { keel_mpmc_chan_t* channel = keel_mpmc_chan_create(2);
    CHECK(230, channel && keel_mpmc_chan_try_send(channel, 1) && keel_mpmc_chan_try_send(channel, 2)); keel_os_thread_t senders[4]; BlockingChannelOp args[4];
    for (size_t i = 0; i < ARRAY_COUNT(args); ++i) {
        args[i] = (BlockingChannelOp){.channel = channel, .value = (int64_t)(100 + i)}; senders[i] = start_thread(run_blocking_channel_op, &args[i]); }
    sleep_ms(20); keel_mpmc_chan_close(channel); join_threads(senders, ARRAY_COUNT(senders));
    for (size_t i = 0; i < ARRAY_COUNT(args); ++i) CHECK(244, test_load(&args[i].status) == KEEL_SYNC_WAIT_CLOSED);
    int64_t value = -1;
    CHECK(247, keel_mpmc_chan_try_recv(channel, &value) && value == 1 && keel_mpmc_chan_try_recv(channel, &value) && value == 2 &&
          !keel_mpmc_chan_try_recv(channel, &value));
    keel_mpmc_chan_destroy(channel); }
typedef struct { const keel_select_arm_t* arms;
    keel_cancel_state_t* cancel; keel_completion_t parked; int64_t timeout; size_t winner; keel_wait_status_t status;
} ParkedSelect;
static void parked_select(void* arg) { ParkedSelect* select = arg;
    observe_park(&select->parked); select->status = keel_select_wait(select->arms, 2, select->cancel, after(select->timeout), &select->winner); observe_park(NULL); }
static void test_mpmc_select_lock_free_wakeup(void) { WS(409, ws, 2);
    keel_mpmc_chan_t* alpha = keel_mpmc_chan_create(1); keel_mpmc_chan_t* beta = keel_mpmc_chan_create(1); CHECK(412, alpha && beta);
    for (int mode = 0; mode < 2; ++mode) {
        const bool sending = mode != 0;
        if (sending) CHECK(415, keel_mpmc_chan_try_send(alpha, 0) && keel_mpmc_chan_try_send(beta, 0));
        int64_t received = -1;
        const keel_select_arm_t arms[] = { sending ? SELECT_SEND(alpha, 11) : SELECT_RECV(alpha, &received),
            sending ? SELECT_SEND(beta, 12) : SELECT_RECV(beta, &received), };
        ParkedSelect wake = {.arms = arms, .timeout = 10 * second, .winner = KEEL_SELECT_NO_ARM}; SPAWN_WS(420, ws, parked_select, &wake);
        WAIT_EVENT(421, &wake.parked, after(second)); int64_t drained = -1;
        if (sending) CHECK_RECV(425, beta, drained, 0);
        else TRY_SEND(428, beta, 77);
        WS_IDLE(430, ws, after(2 * second)); CHECK(431, wake.status == KEEL_WAIT_OK);
        if (sending) {
            CHECK(433, wake.winner == 1); CHECK_RECV(435, beta, drained, 12); CHECK_RECV(437, alpha, drained, 0);
        } else {
            CHECK(440, wake.winner == 1 && received == 77); }
        keel_mpmc_chan_close(alpha); keel_mpmc_chan_close(beta);
        DESTROY_CHANNELS(alpha, beta);
        alpha = keel_mpmc_chan_create(1); beta = keel_mpmc_chan_create(1);
        CHECK(446, alpha && beta); }
    DESTROY_CHANNELS(alpha, beta); keel_ws_sched_destroy(ws); }

static void test_select_arms(void) { keel_mpmc_chan_t* left = keel_mpmc_chan_create(1);
    keel_mpmc_chan_t* right = keel_mpmc_chan_create(1); CHECK(456, left && right); keel_completion_t completion; keel_completion_init(&completion); int64_t value = -1;
    size_t winner; const keel_select_arm_t both_sends[] = {SELECT_SEND(left, 11), SELECT_SEND(right, 12)};
    CHECK(465, keel_select_wait(both_sends, 2, NULL, 0, &winner) == KEEL_WAIT_OK && winner < 2); keel_mpmc_chan_t* chosen = both_sends[winner].as.send.channel;
    keel_mpmc_chan_t* other = both_sends[1 - winner].as.send.channel; CHECK(469, !keel_mpmc_chan_try_recv(other, NULL));
    CHECK_RECV(470, chosen, value, both_sends[winner].as.send.value); TRY_SEND(472, left, 11);
    const keel_select_arm_t recv_or_done[] = { SELECT_RECV(left, &value), SELECT_RECV(right, &value), SELECT_COMPLETION(&completion), };
    CHECK(478, keel_select_wait(recv_or_done, 3, NULL, 0, &winner) == KEEL_WAIT_OK && winner == 0 && value == 11);
    keel_os_thread_t signal = start_thread(signal_completion, &completion);
    CHECK(481, keel_select_wait(recv_or_done, 3, NULL, after(second), &winner) == KEEL_WAIT_OK && winner == 2); keel_os_thread_join(signal); CANCELED_TOKEN(token);
    TRY_SEND(488, left, 17); const keel_select_arm_t cancel_or_recv[] = {recv_or_done[0], SELECT_CANCEL(&token)};
    CHECK(492, keel_select_wait(cancel_or_recv, 2, NULL, 0, &winner) == KEEL_SYNC_WAIT_CANCELED && winner == 1); CHECK_RECV(494, left, value, 17);
    const keel_select_arm_t deadline_or_recv[] = {recv_or_done[0], SELECT_DEADLINE(after(2000000))};
    CHECK(498, keel_select_wait(deadline_or_recv, 2, NULL, after(second), &winner) == KEEL_SYNC_WAIT_TIMED_OUT && winner == 1); keel_mpmc_chan_close(left);
    CHECK(501, keel_select_wait(recv_or_done, 1, NULL, 0, &winner) == KEEL_SYNC_WAIT_CLOSED && winner == 0); DESTROY_CHANNELS(left, right); }
static void test_select_fast_path(void) { keel_mpmc_chan_t* left = keel_mpmc_chan_create(1);
    keel_mpmc_chan_t* right = keel_mpmc_chan_create(1); keel_mpmc_chan_t* empty = keel_mpmc_chan_create(1); CHECK(511, left && right && empty);
    CHECK(512, keel_mpmc_chan_try_send(left, 1) && keel_mpmc_chan_try_send(right, 3)); int64_t value = -1; keel_completion_t completed; keel_completion_init(&completed);
    keel_completion_signal(&completed);
    const keel_select_arm_t arms[] = { SELECT_RECV(left, &value), SELECT_RECV(empty, &value), SELECT_RECV(empty, &value),
        SELECT_RECV(right, &value), SELECT_COMPLETION(&completed), };
    int hits[5] = {0}; size_t winner;
    for (int i = 0; i < 6000; ++i) {
        CHECK(527, keel_select_wait(arms, 5, NULL, 0, &winner) == KEEL_WAIT_OK && (winner == 0 || winner == 3 || winner == 4)); ++hits[winner];
        if (winner != 4)
            CHECK(531, value == (int64_t)(winner == 0 ? 1 : 3) && keel_mpmc_chan_try_send(arms[winner].as.recv.channel, value)); }
    const size_t ready[] = {0, 3, 4};
    for (size_t i = 0; i < ARRAY_COUNT(ready); ++i) {
        const size_t index = ready[i]; CHECK(537, hits[index] > 1500 && hits[index] < 2500); }
    const int64_t expired = after(-1); const keel_select_arm_t deadline_arms[] = {arms[0], arms[4], SELECT_DEADLINE(expired)}; value = -1;
    CHECK(545, keel_select_wait(deadline_arms, 3, NULL, 0, &winner) == KEEL_SYNC_WAIT_TIMED_OUT && winner == 2 && value == -1); CANCELED_TOKEN(canceled);
    CHECK(550, keel_select_wait(deadline_arms, 3, &canceled, expired, &winner) == KEEL_SYNC_WAIT_CANCELED && winner == KEEL_SELECT_NO_ARM &&
          value == -1);
    CHECK(552, keel_mpmc_chan_recv_wait(left, &value, NULL, expired) == KEEL_SYNC_WAIT_TIMED_OUT && value == -1); CHECK_RECV(554, left, value, 1);
    DESTROY_CHANNELS(left, right, empty); }
static void test_select_rendezvous(void) { CHANNEL(562, channel, 0);
    int64_t value = -1; size_t winner; const keel_select_arm_t arms[] = {SELECT_SEND(channel, 42), SELECT_RECV(channel, &value)};
    CHECK(569, !keel_mpmc_chan_try_send(channel, 1) && !keel_mpmc_chan_try_recv(channel, &value));
    CHECK(571, keel_select_wait(arms, 2, NULL, after(2000000), &winner) == KEEL_SYNC_WAIT_TIMED_OUT && winner == KEEL_SELECT_NO_ARM && value == -1); WS(575, ws, 4);
    for (int mode = 0; mode < 2; ++mode) {
        const bool receive = mode != 0;
        for (int i = 0; i < 16; ++i) {
            keel_cancel_state_t cancel; ParkedSelect exchange = {.arms = arms, .cancel = &cancel, .timeout = second, .winner = KEEL_SELECT_NO_ARM};
            keel_cancel_init(&cancel, NULL, 0); value = -1; SPAWN_WS(589, ws, parked_select, &exchange); WAIT_EVENT(595, &exchange.parked, after(second));
            keel_os_thread_t canceler; const bool racing_cancel = i % 2 != 0;
            if (racing_cancel) canceler = start_thread(trigger_cancel, &cancel);
            int64_t received = -1;
            bool committed = receive ? keel_mpmc_chan_try_recv(channel, &received)
                                     : keel_mpmc_chan_try_send(channel, 70);
            if (racing_cancel) keel_os_thread_join(canceler);
            WS_IDLE(603, ws, after(second));
            if (committed) {
                CHECK(605, exchange.status == KEEL_WAIT_OK && exchange.winner == (receive ? 0U : 1U) && (receive ? received == 42 &&
                      value == -1 : received == -1 && value == 70));
            } else {
                CHECK(609, i % 2 != 0 && exchange.status == KEEL_SYNC_WAIT_CANCELED && exchange.winner == KEEL_SELECT_NO_ARM &&
                      received == -1 && value == -1); }
        }
    }
    keel_mpmc_chan_close(channel); CHECK(616, keel_select_wait(arms, 2, NULL, 0, &winner) == KEEL_SYNC_WAIT_CLOSED && winner < 2); keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(channel); }
typedef struct { keel_mpmc_chan_t* channels[2];
    TEST_ATOMIC(unsigned)* seen; int per_worker, items; TEST_ATOMIC(int) received;
    int64_t deadline; TEST_ATOMIC(int64_t) checksum; bool inline_abi;
} SelectStress;
typedef struct { SelectStress* stress; int offset; } SelectProducer;
static void select_stress_send(void* arg) { SelectProducer* producer = arg;
    SelectStress* run = producer->stress;
    for (int i = 0; i < run->per_worker; ++i) {
        const int64_t value = producer->offset + i;
        if (run->inline_abi) {
            keel_abi_select_arm_t arms[] = { ABI_SEND(run->channels[i & 1], value), ABI_SEND(run->channels[(i + 1) & 1], value), }; int64_t status = 0;
            CHECK(1953, keel_abi_select_wait_inline_ex(arms, 2, NULL, &status) >= 0 && status == KEEL_WAIT_OK);
        } else {
            const keel_select_arm_t arms[] = { SELECT_SEND(run->channels[0], value), SELECT_SEND(run->channels[1], value), };
            CHECK(646, keel_select_wait(arms, 2, NULL, run->deadline, NULL) == KEEL_WAIT_OK); }
    }
}
static void select_stress_receive(void* arg) { SelectStress* run = arg;
    int64_t value; const keel_select_arm_t arms[] = {SELECT_RECV(run->channels[0], &value), SELECT_RECV(run->channels[1], &value)};
    for (int i = 0; i < run->per_worker; ++i) {
        if (run->inline_abi) {
            keel_abi_select_arm_t flat[] = {ABI_RECV(run->channels[0]), ABI_RECV(run->channels[1])}; int64_t status = 0; value = -1;
            CHECK(1968, keel_abi_select_wait_inline_ex(flat, 2, &value, &status) >= 0 && status == KEEL_WAIT_OK && value >= 0 && value < run->items);
            CHECK(1971, test_fetch_add(&run->seen[value], 1) == 0); test_fetch_add(&run->received, 1); test_fetch_add(&run->checksum, value);
        } else {
            CHECK(658, keel_select_wait(arms, 2, NULL, run->deadline, NULL) == KEEL_WAIT_OK && value >= 0 && value < run->items &&
                  test_fetch_add(&run->seen[value], 1) == 0); }
    }
}
static void test_select_stress(bool inline_abi) {
    enum { raw_peers = 2, scheduler_peers = 4 };
    const int peers = inline_abi ? raw_peers : scheduler_peers, per_worker = inline_abi ? 50000 : 20000;
    const int items = peers * per_worker;
    TEST_ATOMIC(unsigned)* seen = malloc((size_t)items * sizeof(*seen)); CHECK(0, seen);
    for (int i = 0; i < items; ++i) test_init(&seen[i], 0);
    SelectStress run = {.seen = seen, .per_worker = per_worker, .items = items, .inline_abi = inline_abi};
    for (size_t i = 0; i < ARRAY_COUNT(run.channels); ++i) run.channels[i] = keel_mpmc_chan_create(64);
    SelectProducer senders[scheduler_peers];
    for (int i = 0; i < peers; ++i) senders[i] = (SelectProducer){&run, i * per_worker};
    keel_ws_sched_t* ws = NULL;
    if (inline_abi) {
        CHECK(1939, run.channels[0] && run.channels[1]); keel_os_thread_t threads[2 * raw_peers];
        for (int i = 0; i < peers; ++i) threads[i] = start_thread(select_stress_send, &senders[i]);
        for (int i = 0; i < peers; ++i) threads[peers + i] = start_thread(select_stress_receive, &run);
        join_threads(threads, ARRAY_COUNT(threads)); CHECK(1978, test_load(&run.received) == items && test_load(&run.checksum) == (int64_t)items * (items - 1) / 2);
    } else {
        run.deadline = after(15 * second); ws = keel_ws_sched_create(2 * peers, 0); CHECK(635, ws && run.channels[0] && run.channels[1]);
        for (int i = 0; i < peers; ++i) {
            SPAWN_WS(638, ws, select_stress_send, &senders[i]); SPAWN_WS(650, ws, select_stress_receive, &run); }
        WS_IDLE(664, ws, run.deadline); }
    for (int i = 0; i < items; ++i) CHECK(inline_abi ? 1982 : 665, test_load(&run.seen[i]) == 1);
    if (ws) keel_ws_sched_destroy(ws);
    for (size_t i = 0; i < ARRAY_COUNT(run.channels); ++i) keel_mpmc_chan_destroy(run.channels[i]);
    free(seen);
}
typedef struct { keel_mpmc_chan_t* channels[2];
    keel_cancel_state_t cancel; keel_completion_t started; int64_t output; size_t winner; keel_wait_status_t status; bool sending, cancel_first;
} SelectRace;
static void select_channels(void* arg) { SelectRace* race = arg;
    keel_select_arm_t arms[] = { SELECT_RECV(race->channels[0], &race->output), SELECT_RECV(race->channels[1], &race->output),
        SELECT_CANCEL(&race->cancel), SELECT_DEADLINE(after(300000)), };
    if (race->sending) {
        arms[0] = SELECT_SEND(race->channels[0], 1); arms[1] = SELECT_SEND(race->channels[1], 2); }
    keel_completion_signal(&race->started); race->status = keel_select_wait(arms, 4, NULL, 0, &race->winner); }
static void supply_select_resource(keel_mpmc_chan_t* channel, int64_t value, bool sending) {
    if (sending) {
        int64_t removed = -1; CHECK_RECV(699, channel, removed, 0);
    } else {
        TRY_SEND(701, channel, value); }
}
static void compete_for_select(void* arg) { SelectRace* race = arg;
    if (race->cancel_first) keel_cancel_trigger(&race->cancel);
    supply_select_resource(race->channels[1], 2, race->sending); }
static void test_select_races(bool sending) { WS(707, ws, 4);
    keel_mpmc_chan_t* left = keel_mpmc_chan_create(1); keel_mpmc_chan_t* right = keel_mpmc_chan_create(1); CHECK(710, left && right);
    for (int i = 0; i < 2000; ++i) {
        SelectRace race = { .channels = {left, right}, .output = -1, .winner = KEEL_SELECT_NO_ARM, }; race.sending = sending;
        if (sending) CHECK(715, keel_mpmc_chan_try_send(left, 0) && keel_mpmc_chan_try_send(right, 0));
        keel_cancel_init(&race.cancel, NULL, 0); SPAWN_WS(720, ws, select_channels, &race); WAIT_EVENT(721, &race.started, after(second)); race.cancel_first = i % 2 == 0;
        keel_os_thread_t competitor = start_thread(compete_for_select, &race); supply_select_resource(left, 1, sending); keel_os_thread_join(competitor);
        WS_IDLE(728, ws, after(second));
        if (race.status == KEEL_WAIT_OK) {
            CHECK(730, race.winner < 2 && (sending || race.output == (int64_t)(race.winner + 1)));
        } else {
            CHECK(733, race.output == -1 && ((race.status == KEEL_SYNC_WAIT_CANCELED && race.winner == 2) ||
                  (race.status == KEEL_SYNC_WAIT_TIMED_OUT && race.winner == 3))); }
        for (size_t arm = 0; arm < 2; ++arm) {
            int64_t value = -1; bool remains = keel_mpmc_chan_try_recv(race.channels[arm], &value); bool won = race.status == KEEL_WAIT_OK && race.winner == arm;
            CHECK(742, remains == (sending ? won : !won));
            if (remains) CHECK(743, value == (int64_t)(arm + 1));
            CHECK(744, !keel_mpmc_chan_try_recv(race.channels[arm], NULL)); }
    }
    keel_ws_sched_destroy(ws); DESTROY_CHANNELS(left, right); }
static void test_ordered_select_explicit_deadline(void) { keel_mpmc_chan_t* channel = keel_mpmc_chan_create(1);
    CHECK(758, channel && keel_mpmc_chan_try_send(channel, 41)); const int64_t origin = after(0); int64_t value = -1; size_t winner = 0;
    const keel_select_arm_t arms[] = { {.kind = KEEL_SELECT_ABI_ORDERED, .as = {.deadline_ns = origin}}, SELECT_RECV(channel, &value),
        SELECT_DEADLINE(origin), SELECT_CANCEL(NULL), };
    CHECK(768, keel_select_wait(arms, 4, NULL, origin, &winner) == KEEL_SYNC_WAIT_TIMED_OUT && winner == KEEL_SELECT_NO_ARM && value == -1); CANCELED_TOKEN(canceled);
    CHECK(774, keel_select_wait(arms, 4, &canceled, origin, &winner) == KEEL_SYNC_WAIT_CANCELED && winner == 2 && value == -1);
    CHECK(776, keel_select_wait(arms, 4, NULL, 0, &winner) == KEEL_WAIT_OK && winner == 0 && value == 41); keel_mpmc_chan_destroy(channel); }

static void test_tick_free_expired_scope_cancel(void) { keel_mpmc_chan_t* channel = keel_mpmc_chan_create(1);
    CHECK(783, channel && keel_mpmc_chan_try_send(channel, 41)); CANCEL_TOKEN(scope, after(-1000000)); keel_context_frame_t* frame = keel_current_frame();
    keel_cancel_state_t* previous_cancel = frame->cancel_state; frame->cancel_state = &scope; int64_t sel = keel_abi_select_create(2); CHECK(791, sel);
    keel_abi_select_set_canceled(sel, 0); keel_abi_select_set_recv(sel, 1, (intptr_t)channel); CHECK_ABI(794, sel, 0, KEEL_SYNC_WAIT_CANCELED); int64_t value = -1;
    CHECK_RECV(797, channel, value, 41); keel_abi_select_destroy(sel); TRY_SEND(800, channel, 41);
    keel_select_arm_t inline_arms[] = {SELECT_CANCEL(NULL), SELECT_RECV(channel, NULL)}; value = -1;
    CHECK(807, keel_abi_select_wait_inline(inline_arms, 2, &value) == 0 && value == -1); CHECK_RECV(809, channel, value, 41); TRY_SEND(811, channel, 41);
    keel_abi_select_arm_t flat_arms[] = { {KEEL_SELECT_CANCEL, 0, 0}, ABI_RECV(channel), }; int64_t status = -1; value = -1;
    CHECK(819, keel_abi_select_wait_inline_ex(flat_arms, 2, &value, &status) == 0 && status == KEEL_SYNC_WAIT_TIMED_OUT && value == -1);
    CHECK_RECV(822, channel, value, 41); frame->cancel_state = previous_cancel; keel_mpmc_chan_destroy(channel); }
static void test_abi_select_pre_ready(void) { CANCELED_TOKEN(cancel);
    keel_context_frame_t* frame = keel_current_frame(); keel_cancel_state_t* previous_cancel = frame->cancel_state; frame->cancel_state = &cancel;
    enum Arm { recv, send, tick, canceled };
    for (enum Arm first = recv; first <= canceled; ++first) {
        keel_mpmc_chan_t* ready_recv = keel_mpmc_chan_create(1); keel_mpmc_chan_t* ready_send = keel_mpmc_chan_create(1); int64_t sel = keel_abi_select_create(5);
        CHECK(842, ready_recv && ready_send && sel); TRY_SEND(843, ready_recv, 41);
        for (int i = 3; i >= 0; --i) {
            switch ((first + i) % 4) {
            case recv: keel_abi_select_set_recv(sel, i, (intptr_t)ready_recv); break;
            case send: keel_abi_select_set_send(sel, i, (intptr_t)ready_send, 42); break;
            case tick: keel_abi_select_set_tick(sel, i, 0); break;
            case canceled: keel_abi_select_set_canceled(sel, i); break;
            }
        }
        keel_abi_select_set_canceled(sel, 4); CHECK_ABI(854, sel, 0, first == canceled ? KEEL_SYNC_WAIT_CANCELED : KEEL_WAIT_OK);
        if (first == recv) CHECK(856, keel_abi_select_value(sel) == 41);
        keel_abi_select_destroy(sel); int64_t value = 0; CHECK(859, keel_mpmc_chan_try_recv(ready_recv, &value) == (first != recv));
        if (first != recv) CHECK(860, value == 41);
        CHECK(861, keel_mpmc_chan_try_recv(ready_send, &value) == (first == send));
        if (first == send) CHECK(862, value == 42);
        DESTROY_CHANNELS(ready_recv, ready_send); }
    frame->cancel_state = previous_cancel; }
static void test_abi_select_inline_fast_path(void) { keel_mpmc_chan_t* empty = keel_mpmc_chan_create(1);
    keel_mpmc_chan_t* ready = keel_mpmc_chan_create(1); CHECK(872, empty && ready && keel_mpmc_chan_try_send(ready, 7));
    keel_select_arm_t arms[] = {SELECT_RECV(empty, NULL), SELECT_RECV(ready, NULL)}; int64_t value = -1;
    CHECK(878, keel_abi_select_wait_inline(arms, 2, &value) == 1 && value == 7); TRY_SEND(880, ready, 7);
    keel_select_arm_t with_tick[] = {SELECT_RECV(ready, NULL), SELECT_DEADLINE(0)}; CHECK(885, keel_abi_select_wait_inline(with_tick, 2, &value) == 0 && value == 7);
    CHECK(887, keel_abi_select_wait_inline(NULL, 2, &value) == -1 && keel_abi_select_wait_inline(arms, 17, &value) == -1); DESTROY_CHANNELS(empty, ready); }
static void test_abi_select_inline_ex_channel_fast_path(void) { keel_mpmc_chan_t* empty = keel_mpmc_chan_create(1);
    keel_mpmc_chan_t* ready = keel_mpmc_chan_create(1); keel_mpmc_chan_t* closed = keel_mpmc_chan_create(2);
    CHECK(898, empty && ready && closed && keel_mpmc_chan_try_send(ready, 7)); TRY_SEND(900, closed, 41); keel_mpmc_chan_close(closed);
    keel_abi_select_arm_t arms[] = {ABI_RECV(empty), ABI_RECV(ready)}; int64_t value = -1, status = -1;
    CHECK(909, keel_abi_select_wait_inline_ex(arms, 2, &value, &status) == 1 && status == KEEL_WAIT_OK && value == 7); TRY_SEND(912, ready, 7);
    keel_abi_select_arm_t drain_and_closed[] = {ABI_RECV(closed), ABI_RECV(ready)}; value = -1;
    CHECK(919, keel_abi_select_wait_inline_ex(drain_and_closed, 2, &value, &status) == 0 && status == KEEL_WAIT_OK && value == 41); value = -123;
    CHECK(923, keel_abi_select_wait_inline_ex(drain_and_closed, 2, &value, &status) == 0 && status == KEEL_SYNC_WAIT_CLOSED && value == -123);
    keel_abi_select_arm_t closed_after_empty[] = {ABI_RECV(empty), ABI_RECV(closed)};
    CHECK(931, keel_abi_select_wait_inline_ex(closed_after_empty, 2, &value, &status) == 1 && status == KEEL_SYNC_WAIT_CLOSED); CHANNEL(936, send_closed, 1);
    keel_mpmc_chan_close(send_closed); keel_abi_select_arm_t send_only[] = {ABI_SEND(send_closed, 9)};
    CHECK(941, keel_abi_select_wait_inline_ex(send_only, 1, &value, &status) == 0 && status == KEEL_SYNC_WAIT_CLOSED);
    DESTROY_CHANNELS(send_closed, empty, ready, closed); }
static void test_abi_select_closed(void) {
    int64_t closed = keel_vthread_chan_create(1); int64_t blocked = keel_vthread_chan_create(1); int64_t sel = keel_abi_select_create(3);
    CHECK(955, closed && blocked && sel); CHECK(956, keel_vthread_chan_send(closed, INT64_MIN) == KEEL_WAIT_OK); keel_vthread_chan_close(closed);
    keel_abi_select_set_recv(sel, 0, blocked); keel_abi_select_set_recv(sel, 1, closed); keel_abi_select_set_send(sel, 2, closed, 1);
    CHECK_ABI(961, sel, 1, KEEL_WAIT_OK); CHECK(962, keel_abi_select_value(sel) == INT64_MIN); CHECK_ABI(963, sel, 1, KEEL_SYNC_WAIT_CLOSED);
    keel_abi_select_set_recv(sel, 1, blocked); CHECK_ABI(965, sel, 2, KEEL_SYNC_WAIT_CLOSED); keel_abi_select_destroy(sel); keel_vthread_chan_destroy(blocked);
    keel_vthread_chan_destroy(closed); }
static void test_abi_select_ticks(void) { const int64_t delay = 2000000;
    int64_t channel = keel_vthread_chan_create(1); int64_t sel = keel_abi_select_create(9); CHECK(975, channel && sel); keel_abi_select_set_recv(sel, 0, channel);
    keel_abi_select_set_canceled(sel, 1);
    for (int i = 2; i < 9; ++i) keel_abi_select_set_tick(sel, i, INT64_MAX);
    keel_abi_select_set_tick(sel, 3, delay * 3); keel_abi_select_set_tick(sel, 6, delay); keel_abi_select_set_tick(sel, 7, delay); sleep_ms(8);
    for (int i = 0; i < 2; ++i) {
        uint64_t start = keel_monotonic_now_ns(); CHECK_ABI(985, sel, 6, KEEL_WAIT_OK); CHECK(986, keel_monotonic_now_ns() - start >= delay); }
    keel_abi_select_destroy(sel); keel_vthread_chan_destroy(channel); }
typedef enum { matched, unmatched, channel_race } SelectCancelScenario;
typedef struct { int64_t channel; SelectCancelScenario scenario; keel_completion_t parked; bool received; } SelectCancelTest;
#define SCOPED_TASK(name) static int name(keel_cancel_state_t* cancel, void* arg, int64_t* out)
#define UNUSED_SCOPE_OUTPUT (void)out
#define UNUSED_SCOPE_METADATA (void)cancel; UNUSED_SCOPE_OUTPUT
SCOPED_TASK(wait_for_abi_cancel) {
    UNUSED_SCOPE_METADATA; SelectCancelTest* test = arg; int64_t sel = keel_abi_select_create(4); CHECK(1003, sel); keel_abi_select_set_recv(sel, 0, test->channel);
    keel_abi_select_set_tick(sel, 1, 5 * second);
    if (test->scenario != unmatched) {
        keel_abi_select_set_canceled(sel, 2); keel_abi_select_set_canceled(sel, 3);
    } else {
        keel_abi_select_set_recv(sel, 2, test->channel); keel_abi_select_set_recv(sel, 3, test->channel); }
    observe_park(&test->parked); int64_t winner = keel_abi_select_wait(sel); observe_park(NULL);
    if (test->scenario == channel_race && winner == 0) {
        CHECK(1017, keel_abi_select_status(sel) == KEEL_WAIT_OK && keel_abi_select_value(sel) == 98); test->received = true;
    } else {
        CHECK(1021, winner == (test->scenario == unmatched ? -1 : 2) && keel_abi_select_status(sel) == KEEL_SYNC_WAIT_CANCELED); }
    keel_abi_select_destroy(sel);
    return 0; }
static void send_during_abi_cancel(void* arg) { SelectCancelTest* test = arg;
    CHECK(1041, keel_vthread_chan_send(test->channel, 98) == KEEL_WAIT_OK); }
static void test_abi_select_cancellation(void) { WS(1030, ws, 2);
    for (SelectCancelScenario scenario = matched; scenario <= channel_race; ++scenario) {
        SelectCancelTest test = {.channel = keel_vthread_chan_create(1), .scenario = scenario}; keel_vscope_t* scope = keel_vscope_create_ws(ws, NULL, 0);
        CHECK(1035, test.channel && scope && keel_vscope_spawn(scope, wait_for_abi_cancel, &test) == KEEL_SPAWN_OK); WAIT_EVENT(1037, &test.parked, after(second));
        keel_os_thread_t sender = {0};
        if (scenario == channel_race) sender = start_thread(send_during_abi_cancel, &test);
        keel_vscope_cancel(scope);
        if (scenario == channel_race) keel_os_thread_join(sender);
        WS_IDLE(1048, ws, after(second)); keel_vscope_destroy(scope); int64_t slot = keel_vthread_slot_create(); CHECK(1051, slot);
        if (scenario == channel_race) {
            CHECK(1053, keel_vthread_chan_try_recv(test.channel, slot) == !test.received);
            if (!test.received) CHECK(1055, keel_vthread_slot_value(slot) == 98);
        }
        CHECK(1057, keel_vthread_chan_send(test.channel, 99) == KEEL_WAIT_OK && keel_vthread_chan_try_recv(test.channel, slot) &&
              keel_vthread_slot_value(slot) == 99);
        keel_vthread_slot_destroy(slot); keel_vthread_chan_destroy(test.channel); }
    keel_ws_sched_destroy(ws); }
enum { abi_producers = 4 }; enum { abi_items = 2400 };
typedef struct { int64_t channels[2]; TEST_ATOMIC(unsigned) seen[abi_items]; TEST_ATOMIC(int) producers_left; } AbiSelectStress;
typedef struct { AbiSelectStress* stress; int index; } AbiSelectProducer;
static void abi_select_produce(void* arg) { AbiSelectProducer* producer = arg;
    AbiSelectStress* stress = producer->stress; int64_t sel = keel_abi_select_create(3); CHECK(1084, sel); keel_abi_select_set_tick(sel, 2, 5 * second);
    for (int i = producer->index; i < abi_items; i += abi_producers) {
        int first = (i / abi_producers + producer->index) % 2; keel_abi_select_set_send(sel, 0, stress->channels[first], i);
        keel_abi_select_set_send(sel, 1, stress->channels[1 - first], i); int64_t winner = keel_abi_select_wait(sel);
        CHECK(1091, (winner == 0 || winner == 1) && keel_abi_select_status(sel) == KEEL_WAIT_OK); }
    keel_abi_select_destroy(sel);
    if (test_fetch_sub(&stress->producers_left, 1) == 1) {
        for (size_t i = 0; i < ARRAY_COUNT(stress->channels); ++i) keel_vthread_chan_close(stress->channels[i]);
    }
}
static void abi_select_consume(void* arg) { AbiSelectStress* stress = arg;
    int64_t sel = keel_abi_select_create(3); CHECK(1103, sel); keel_abi_select_set_recv(sel, 0, stress->channels[0]);
    keel_abi_select_set_recv(sel, 1, stress->channels[1]); keel_abi_select_set_tick(sel, 2, 5 * second); int open = 2;
    while (open) {
        int64_t winner = keel_abi_select_wait(sel); CHECK(1110, winner == 0 || winner == 1);
        if (keel_abi_select_status(sel) == KEEL_SYNC_WAIT_CLOSED) {
            keel_abi_select_set_canceled(sel, winner); --open;
        } else {
            int64_t value = keel_abi_select_value(sel); CHECK(1116, keel_abi_select_status(sel) == KEEL_WAIT_OK && value >= 0 && value < abi_items);
            CHECK(1118, test_fetch_add(&stress->seen[value], 1) == 0); }
    }
    keel_abi_select_destroy(sel); }
static void test_abi_select_cross_carrier(void) { AbiSelectStress stress = {.producers_left = abi_producers};
    stress.channels[0] = keel_vthread_chan_create(1); stress.channels[1] = keel_vthread_chan_create(2);
    int64_t ws = keel_vthread_isolated_create(abi_producers + 2, 0), local = keel_vthread_local_create(0); CHECK(1128, ws && local && stress.channels[0] && stress.channels[1]);
    AbiSelectProducer producers[abi_producers] = {{&stress, 0}, {&stress, 1}, {&stress, 2}, {&stress, 3}};
    for (int i = 0; i < abi_producers; ++i) {
        // Keep producers independent of local consumers waiting for close.
        int64_t manager = i % 2 ? local : ws;
        CHECK(1132, keel_vthread_spawn_native(manager, abi_select_consume, &stress) == KEEL_SPAWN_OK &&
              keel_vthread_spawn_native(ws, abi_select_produce, &producers[i]) == KEEL_SPAWN_OK); }
    CHECK(1136, keel_vthread_join(local, after(10 * second)) && keel_vthread_join(ws, after(second)));
    for (size_t i = 0; i < ARRAY_COUNT(stress.seen); ++i) CHECK(1138, test_load(&stress.seen[i]) == 1);
    keel_vthread_destroy(local); keel_vthread_destroy(ws);
    for (size_t i = 0; i < ARRAY_COUNT(stress.channels); ++i) keel_vthread_chan_destroy(stress.channels[i]);
}
typedef struct { keel_oneshot_i64_t oneshot;
    keel_watch_i64_t watch; keel_broadcast_i64_t broadcast; keel_completion_t ready, watch_parked, broadcast_parked, sent;
} ChannelFamilies;
static void receive_channel_families(void* arg) { ChannelFamilies* channels = arg;
    uint64_t cursor = keel_broadcast_i64_subscribe(&channels->broadcast); uint64_t version = 0; int64_t value = -1;
    CHECK(1159, keel_watch_i64_changed_wait(&channels->watch, &version, &value, NULL, after(second)) == KEEL_WAIT_OK && version == 1 && value == 10);
    keel_completion_signal(&channels->ready); CHECK(1162, keel_oneshot_i64_recv_wait(&channels->oneshot, &value, NULL, after(second)) == KEEL_WAIT_OK && value == 30);
    CHECK(1164, keel_oneshot_i64_recv_wait(&channels->oneshot, &value, NULL, 0) == KEEL_SYNC_WAIT_CLOSED && value == 30); observe_park(&channels->watch_parked);
    CHECK(1167, keel_watch_i64_changed_wait(&channels->watch, &version, &value, NULL, after(second)) == KEEL_WAIT_OK && version == 2 && value == 20);
    observe_park(&channels->broadcast_parked);
    CHECK(1170, keel_broadcast_i64_recv_wait(&channels->broadcast, &cursor, &value, NULL, NULL, after(second)) == KEEL_WAIT_OK &&
          cursor == 1 && value == -10);
    observe_park(NULL); WAIT_EVENT(1173, &channels->sent, after(second)); value = -1; uint64_t skipped = 0;
    CHECK(1177, keel_broadcast_i64_recv_wait(&channels->broadcast, &cursor, &value, &skipped, NULL, after(second)) == KEEL_SYNC_WAIT_LAGGED &&
          cursor == 5 && skipped == 4 && value == -1);
    CHECK(1179, keel_broadcast_i64_recv_wait(&channels->broadcast, &cursor, &value, &skipped, NULL, after(second)) == KEEL_WAIT_OK &&
          cursor == 6 && value == 4);
    uint64_t independent = 5; CHECK(1182, keel_broadcast_i64_try_recv(&channels->broadcast, &independent, &value, NULL) == KEEL_BCAST_OK && value == 4); }
static void send_channel_families(void* arg) { ChannelFamilies* channels = arg;
    WAIT_EVENT(1188, &channels->ready, after(second)); CHECK(1189, keel_oneshot_i64_send(&channels->oneshot, 30));
    CHECK(1190, !keel_oneshot_i64_send(&channels->oneshot, 31)); WAIT_EVENT(1191, &channels->watch_parked, after(second)); keel_watch_i64_send(&channels->watch, 20);
    WAIT_EVENT(1194, &channels->broadcast_parked, after(second)); keel_broadcast_i64_send(&channels->broadcast, -10);
    for (int i = 0; i < 20; ++i) keel_broadcast_i64_send(&channels->broadcast, i);
    keel_completion_signal(&channels->sent); }

static void test_channel_families(void) { WS(1203, ws, 4);
    for (int mode = 0; mode < 2; ++mode) {
        const bool raw_receiver = mode != 0; ChannelFamilies channels = {0}; keel_oneshot_i64_init(&channels.oneshot); keel_watch_i64_init(&channels.watch, 10);
        keel_broadcast_i64_init(&channels.broadcast); keel_os_thread_fn_t os_task = raw_receiver ? receive_channel_families : send_channel_families;
        keel_os_thread_fn_t ws_task = raw_receiver ? send_channel_families : receive_channel_families; keel_os_thread_t thread = start_thread(os_task, &channels);
        SPAWN_WS(1216, ws, ws_task, &channels); WS_IDLE(1217, ws, after(5 * second)); keel_os_thread_join(thread); }
    keel_ws_sched_destroy(ws); keel_oneshot_i64_t oneshot; keel_oneshot_i64_init(&oneshot); keel_oneshot_i64_close(&oneshot);
    CHECK(1225, !keel_oneshot_i64_send(&oneshot, 15) && keel_oneshot_i64_recv_wait(&oneshot, NULL, NULL, 0) == KEEL_SYNC_WAIT_CLOSED); keel_watch_i64_t watch;
    keel_watch_i64_init(&watch, 1); CANCELED_TOKEN(token); uint64_t version = 0; int64_t value = -1;
    CHECK(1236, keel_watch_i64_changed_wait(&watch, &version, &value, &token, 0) == KEEL_SYNC_WAIT_CANCELED && version == 0 && value == -1);
    keel_broadcast_i64_t broadcast; keel_broadcast_i64_init(&broadcast); uint64_t cursor = 0;
    CHECK(1241, keel_broadcast_i64_recv_wait(&broadcast, &cursor, &value, NULL, NULL, after(1000000)) == KEEL_SYNC_WAIT_TIMED_OUT &&
          cursor == 0 && value == -1); }
typedef struct { keel_comutex_t mutex;
    keel_semaphore_t semaphore; keel_upgradable_rwlock_t rwlock; keel_shutdown_t shutdown; keel_completion_t parked[5], writing, release_writer;
} LockHandoff;
static void wait_for_lock_handoffs(void* arg) { LockHandoff* handoff = arg;
    observe_park(&handoff->parked[0]); CHECK(1261, keel_comutex_lock(&handoff->mutex, NULL, after(second)) == KEEL_WAIT_OK); keel_comutex_unlock(&handoff->mutex);
    observe_park(&handoff->parked[1]); CHECK(1264, keel_semaphore_acquire_wait(&handoff->semaphore, NULL, after(second)) == KEEL_WAIT_OK);
    observe_park(&handoff->parked[2]); CHECK(1267, keel_shutdown_wait(&handoff->shutdown, NULL, after(second)) == KEEL_WAIT_OK);
    CHECK(1268, keel_upgradable_rwlock_upgradable_wait(&handoff->rwlock, NULL, after(second)) == KEEL_WAIT_OK); observe_park(&handoff->parked[3]);
    CHECK(1271, keel_upgradable_rwlock_upgrade_wait(&handoff->rwlock, NULL, after(second)) == KEEL_WAIT_OK); observe_park(NULL);
    keel_completion_signal(&handoff->writing); WAIT_EVENT(1275, &handoff->release_writer, after(second)); keel_upgradable_rwlock_write_unlock(&handoff->rwlock);
    observe_park(&handoff->parked[4]); CHECK(1279, keel_upgradable_rwlock_write_wait(&handoff->rwlock, NULL, after(second)) == KEEL_WAIT_OK);
    keel_upgradable_rwlock_write_unlock(&handoff->rwlock); observe_park(NULL); }
static void wait_for_handoff_park(LockHandoff* handoff, size_t phase) { WAIT_EVENT(1302, &handoff->parked[phase], after(second)); }
static void release_lock_handoffs(void* arg) { LockHandoff* handoff = arg;
    wait_for_handoff_park(handoff, 0); keel_comutex_unlock(&handoff->mutex); wait_for_handoff_park(handoff, 1); keel_semaphore_release(&handoff->semaphore);
    wait_for_handoff_park(handoff, 2); keel_shutdown_trigger(&handoff->shutdown); wait_for_handoff_park(handoff, 3);
    CHECK(1312, !keel_upgradable_rwlock_try_read(&handoff->rwlock)); keel_upgradable_rwlock_read_unlock(&handoff->rwlock);
    WAIT_EVENT(1314, &handoff->writing, after(second)); CHECK(1315, keel_upgradable_rwlock_read_wait(&handoff->rwlock, NULL, after(2000000)) == KEEL_SYNC_WAIT_TIMED_OUT);
    CANCELED_TOKEN(canceled); CHECK(1320, keel_upgradable_rwlock_write_wait(&handoff->rwlock, &canceled, 0) == KEEL_SYNC_WAIT_CANCELED);
    keel_completion_signal(&handoff->release_writer); CHECK(1324, keel_upgradable_rwlock_read_wait(&handoff->rwlock, NULL, after(second)) == KEEL_WAIT_OK);
    keel_upgradable_rwlock_read_unlock(&handoff->rwlock); }
static void test_lock_handoffs(void) { LockHandoff handoff = {0};
    keel_comutex_init(&handoff.mutex); keel_semaphore_init(&handoff.semaphore, 0); keel_upgradable_rwlock_init(&handoff.rwlock); keel_shutdown_init(&handoff.shutdown);
    LOCAL(1295, local, 0); CHECK(1296, keel_comutex_try_lock(&handoff.mutex)); CHECK(1297, keel_upgradable_rwlock_try_read(&handoff.rwlock));
    SPAWN_LOCAL(1298, local, wait_for_lock_handoffs, &handoff); keel_os_thread_t remote = start_thread(release_lock_handoffs, &handoff);
    LOCAL_IDLE(1328, local, after(5 * second)); keel_os_thread_join(remote); CHECK(1330, !keel_semaphore_try_acquire(&handoff.semaphore)); CANCELED_TOKEN(canceled);
    keel_semaphore_release(&handoff.semaphore);
    CHECK(1335, keel_semaphore_acquire_wait(&handoff.semaphore, &canceled, 0) == KEEL_SYNC_WAIT_CANCELED &&
          keel_semaphore_try_acquire(&handoff.semaphore));
    CHECK(1337, keel_upgradable_rwlock_try_read(&handoff.rwlock) && keel_upgradable_rwlock_try_upgradable(&handoff.rwlock));
    CHECK(1339, keel_upgradable_rwlock_upgrade_wait(&handoff.rwlock, NULL, after(1000000)) == KEEL_SYNC_WAIT_TIMED_OUT);
    CHECK(1341, !keel_upgradable_rwlock_try_upgradable(&handoff.rwlock)); keel_upgradable_rwlock_upgradable_unlock(&handoff.rwlock);
    keel_upgradable_rwlock_read_unlock(&handoff.rwlock); keel_local_sched_destroy(local); }
typedef struct { keel_comutex_t mutex; int count; } MutexCounter;
static void increment_under_mutex(void* arg) { MutexCounter* counter = arg;
    for (int i = 0; i < 500; ++i) {
        CHECK(1355, keel_comutex_lock(&counter->mutex, NULL, after(5 * second)) == KEEL_WAIT_OK); ++counter->count; keel_comutex_unlock(&counter->mutex); }
}
static void test_comutex_contention(void) { WS(1363, ws, 4);
    MutexCounter counter = {0}; keel_comutex_init(&counter.mutex); keel_os_thread_t first = start_thread(increment_under_mutex, &counter);
    keel_os_thread_t second_thread = start_thread(increment_under_mutex, &counter);
    for (int i = 0; i < 4; ++i) SPAWN_WS(1369, ws, increment_under_mutex, &counter);
    keel_os_thread_join(first); keel_os_thread_join(second_thread); CHECK(1373, keel_ws_sched_wait_idle(ws, after(5 * second)) && counter.count == 3000);
    keel_ws_sched_destroy(ws); }
typedef struct {
    keel_once_t once;
    keel_once_map_t* map;
    keel_completion_t started, parked;
    TEST_ATOMIC(int) calls;
    int published;
    bool trap;
} OnceRetry;
static bool initialize_once(void* arg) { OnceRetry* retry = arg;
    if (test_fetch_add(&retry->calls, 1) == 0) {
        keel_completion_signal(&retry->started); WAIT_EVENT(1390, &retry->parked, after(second));
        if (retry->trap) keel_trap("once leader trapped");
        return false; }
    retry->published = 42;
    return true; }
static int64_t load_once_map(int64_t key, void* arg) {
    CHECK(0, initialize_once(arg));
    return key + 1;
}
static int64_t run_once_retry(void* arg) {
    OnceRetry* retry = arg;
    if (!retry->map) return keel_once_call(&retry->once, initialize_once, retry, NULL, after(second));
    int64_t value = 0;
    const keel_wait_status_t result = keel_once_map_get_wait(
        retry->map, 41, load_once_map, retry, &value, NULL, after(second));
    CHECK(0, result != KEEL_WAIT_OK || value == 42);
    return result;
}
static void retry_once(void* arg) { OnceRetry* retry = arg;
    WAIT_EVENT(1400, &retry->started, after(second)); observe_park(&retry->parked);
    CHECK(1402, run_once_retry(retry) == KEEL_WAIT_OK && retry->published == 42); observe_park(NULL); }
static void lead_once(void* arg) { OnceRetry* retry = arg;
    if (retry->trap) {
        keel_trap_info_t info = {0};
        CHECK(0, !keel_rt_isolate_call(run_once_retry, retry, NULL, NULL, NULL, &info));
        CHECK(0, strcmp(info.message, "once leader trapped") == 0);
    } else {
        CHECK(1415, run_once_retry(retry) == KEEL_SYNC_WAIT_INIT_FAILED);
    }
}
static void test_once_retry(bool trap, bool use_map) {
    OnceRetry retry = {.trap = trap};
    if (use_map) {
        retry.map = keel_once_map_create();
        CHECK(0, retry.map);
    }
    keel_once_init(&retry.once); LOCAL(1413, local, 0); keel_os_thread_t leader = start_thread(lead_once, &retry); SPAWN_LOCAL(1418, local, retry_once, &retry);
    LOCAL_IDLE(1419, local, after(5 * second)); keel_os_thread_join(leader);
    CHECK(1421, run_once_retry(&retry) == KEEL_WAIT_OK && test_load(&retry.calls) == 2 &&
          retry.published == 42);
    keel_once_map_destroy(retry.map);
    keel_local_sched_destroy(local); }

typedef struct {
    keel_cleanup_node_t node;
    int calls, cleanups;
} OnceLiveCleanup;

static void run_once_live_cleanup(void* arg, keel_cleanup_reason_t reason) {
    OnceLiveCleanup* test = arg;
    CHECK(0, reason == KEEL_CLEANUP_NORMAL);
    ++test->cleanups;
}

static bool initialize_with_live_cleanup(void* arg) {
    OnceLiveCleanup* test = arg;
    ++test->calls;
    keel_cleanup_push(&test->node, KEEL_CLEANUP_KIND_DEFER, run_once_live_cleanup, test);
    return true;
}

static int64_t load_with_live_cleanup(int64_t key, void* arg) {
    initialize_with_live_cleanup(arg);
    return key + 1;
}

static void test_once_live_cleanup(bool use_map) {
    OnceLiveCleanup test = {0};
    keel_cleanup_node_t* mark = keel_cleanup_top();
    keel_once_t once;
    keel_once_init(&once);
    keel_once_map_t* map = use_map ? keel_once_map_create() : NULL;
    CHECK(0, !use_map || map);
    for (int i = 0; i < 2; ++i) {
        if (use_map) {
            int64_t value = 0;
            CHECK(0, keel_once_map_get_wait(map, 41, load_with_live_cleanup, &test, &value,
                                           NULL, 0) == KEEL_WAIT_OK && value == 42);
        } else {
            CHECK(0, keel_once_call(&once, initialize_with_live_cleanup, &test, NULL, 0) == KEEL_WAIT_OK);
        }
        CHECK(0, keel_cleanup_top() == &test.node && test.node.prev == mark);
        CHECK(0, test.calls == 1 && test.cleanups == 0);
    }
    keel_cleanup_unwind_to(mark, KEEL_CLEANUP_NORMAL);
    CHECK(0, keel_cleanup_top() == mark && test.cleanups == 1);
    keel_once_map_destroy(map);
}

typedef struct { keel_singleflight_t flight; keel_once_map_t* map; bool legacy_follower; keel_completion_t started, parked; TEST_ATOMIC(int) calls; } FlightTest;
static int64_t load_flight(int64_t key, void* arg) { FlightTest* test = arg;
    if (test_fetch_add(&test->calls, 1) == 0) {
        keel_completion_signal(&test->started); WAIT_EVENT(1439, &test->parked, after(second)); }
    return key * 100; }
static void run_flight(FlightTest* test, bool follower) { int64_t value = -1;
    bool shared = false;
    if (follower && test->legacy_follower) {
        CHECK(1449, keel_singleflight_do(&test->flight, 7, load_flight, test, &shared) == 700 && shared); return; }
    keel_wait_status_t status = test->map
        ? keel_once_map_get_wait(test->map, 7, load_flight, test, &value, NULL, after(second))
        : keel_singleflight_do_wait(&test->flight, 7, load_flight, test, &value, &shared, NULL, after(second));
    CHECK(1456, status == KEEL_WAIT_OK && value == 700);
    if (!test->map) CHECK(1457, shared == follower);
}
static void lead_flight(void* arg) {
    run_flight(arg, false); }
static void join_flight(void* arg) { FlightTest* test = arg;
    WAIT_EVENT(1462, &test->started, after(second)); observe_park(&test->parked); run_flight(test, true); observe_park(NULL); }
static void test_singleflight_and_once_map(void) { WS(1470, ws, 4);
    for (int mode = 0; mode < 3; ++mode) {
        FlightTest test = {0}; bool cached = mode == 1; test.map = cached ? keel_once_map_create() : NULL; test.legacy_follower = mode == 2;
        CHECK(1476, !cached || test.map); keel_singleflight_init(&test.flight); keel_os_thread_t leader = start_thread(lead_flight, &test);
        SPAWN_WS(1481, ws, join_flight, &test); keel_os_thread_join(leader); WS_IDLE(1483, ws, after(5 * second)); CHECK(1484, test_load(&test.calls) == 1);
        if (test.legacy_follower) {
            bool shared = false; CHECK(1487, keel_singleflight_do(&test.flight, 7, load_flight, &test, &shared) == 700 && shared && test_load(&test.calls) == 1); }
        run_flight(&test, false); CHECK(1491, test_load(&test.calls) == (cached ? 1 : 2));
        if (cached) {
            CANCELED_TOKEN(token); int64_t value = -1;
            CHECK(1497, keel_once_map_get_wait(test.map, 8, load_flight, &test, &value, &token, 0) == KEEL_SYNC_WAIT_CANCELED && value == -1 &&
                  test_load(&test.calls) == 1);
            CHECK(1500, keel_once_map_get_wait(test.map, 8, load_flight, &test, &value, NULL, 0) == KEEL_WAIT_OK && value == 800 &&
                  test_load(&test.calls) == 2); }
        keel_once_map_destroy(test.map); }
    keel_ws_sched_destroy(ws); }

typedef struct {
    keel_singleflight_t flight;
    keel_completion_t release_loader;
    unsigned loads;
    bool trap;
} ParkedFlight;

typedef struct {
    ParkedFlight* test;
    keel_completion_t parked;
    keel_wait_status_t status;
    int64_t value;
    bool shared;
} ParkedFlightCall;

static int64_t load_parked_flight(int64_t key, void* arg) {
    ParkedFlight* test = arg;
    if (++test->loads == 1) {
        WAIT_EVENT(3240, &test->release_loader, after(5 * second));
        if (test->trap) keel_trap("single-flight loader trapped");
    }
    return key * 100;
}

static int64_t run_parked_flight(void* arg) {
    ParkedFlightCall* call = arg;
    ParkedFlight* test = call->test;
    observe_park(&call->parked);
    call->status = keel_singleflight_do_wait(&test->flight, 7, load_parked_flight, test,
                                            &call->value, &call->shared, NULL, after(5 * second));
    observe_park(NULL);
    return 0;
}

static void lead_parked_flight(void* arg) {
    ParkedFlightCall* call = arg;
    keel_trap_info_t trap = {0};
    bool ok = keel_rt_isolate_call(run_parked_flight, call, NULL, NULL, NULL, &trap);
    CHECK(3241, ok == !call->test->trap);
    if (!ok) CHECK(3242, strcmp(trap.message, "single-flight loader trapped") == 0);
}

static void follow_parked_flight(void* arg) {
    (void)run_parked_flight(arg);
}

static void test_suspended_singleflight(bool trap) {
    WS(3243, ws, 3);
    ParkedFlight test = {.trap = trap};
    keel_singleflight_init(&test.flight);
    ParkedFlightCall leader = {.test = &test};
    ParkedFlightCall followers[] = {{.test = &test}, {.test = &test}};
    SPAWN_WS(3244, ws, lead_parked_flight, &leader);
    WAIT_EVENT(3245, &leader.parked, after(5 * second));
    for (size_t i = 0; i < ARRAY_COUNT(followers); ++i) {
        SPAWN_WS(3247, ws, follow_parked_flight, &followers[i]);
        WAIT_EVENT(3248, &followers[i].parked, after(5 * second));
    }
    CHECK(3254, keel_ws_sched_stats(ws).active_tasks == 3 && test.loads == 1);
    keel_completion_signal(&test.release_loader);
    WS_IDLE(3249, ws, after(5 * second));

    if (!trap) CHECK(3250, leader.status == KEEL_WAIT_OK && leader.value == 700 && !leader.shared);
    unsigned shared = 0;
    for (size_t i = 0; i < ARRAY_COUNT(followers); ++i) {
        CHECK(3251, followers[i].status == KEEL_WAIT_OK && followers[i].value == 700);
        shared += followers[i].shared;
    }
    CHECK(3252, shared == (trap ? 1u : 2u) && test.loads == (trap ? 2u : 1u));
    ParkedFlightCall retry = {.test = &test};
    (void)run_parked_flight(&retry);
    CHECK(3253, retry.status == KEEL_WAIT_OK && retry.value == 700 && !retry.shared);
    keel_ws_sched_destroy(ws);
}

typedef struct { keel_ws_sched_t* ws;
    keel_local_sched_t* local; keel_mpmc_chan_t* channel; keel_vsupervisor_t* supervisor; keel_cancel_state_t root; keel_shutdown_t never_triggered;
    keel_completion_t owner_parked, child_parked, child_canceled, allow_exit; TEST_ATOMIC(bool) child_exited, owner_exited; bool detached;
} ScopeTest;
static keel_vscope_t* make_scope(ScopeTest* test, keel_cancel_state_t* parent, int64_t deadline) {
    return keel_vscope_create_ws(test->ws, parent, deadline); }
static int nested_scope_leaf(keel_cancel_state_t* cancel, void* arg, int64_t* result) {
    (void)result; ScopeTest* test = arg; CHECK(1528, cancel == keel_cancel_current() && cancel->deadline_ns == test->root.deadline_ns); observe_park(&test->child_parked);
    int64_t out = -1; keel_wait_status_t status = keel_mpmc_chan_recv_wait(test->channel, &out, cancel, 0); observe_park(NULL);
    CHECK(1534, status == KEEL_SYNC_WAIT_CANCELED && out == -1);
    keel_completion_signal(&test->child_canceled);
    uint64_t shield = keel_cancel_shield_enter(5 * second);
    WAIT_EVENT(1536, &test->allow_exit, 0);
    keel_cancel_shield_leave(shield);
    test_store(&test->child_exited, true);
    return -1; }
SCOPED_TASK(nested_scope) {
    UNUSED_SCOPE_OUTPUT; ScopeTest* test = arg; CHECK(1544, cancel == keel_cancel_current()); keel_vscope_t* nested = make_scope(test, NULL, 0);
    CHECK(1546, nested && keel_vscope_spawn(nested, nested_scope_leaf, test) == KEEL_SPAWN_OK); CHECK(1548, keel_vscope_join(nested) == -1); keel_vscope_destroy(nested);
    return -1; }
SCOPED_TASK(fail_scope_child) {
    UNUSED_SCOPE_METADATA; ScopeTest* test = arg; WAIT_EVENT(1555, &test->child_parked, after(5 * second)); WAIT_EVENT(1557, &test->owner_parked, after(5 * second));
    return 503; }
static void join_scope_children(void* arg) { ScopeTest* test = arg;
    keel_vscope_t* scope = make_scope(test, &test->root, 0); CHECK(1565, scope); CHECK(1566, keel_vscope_spawn(scope, nested_scope, test) == KEEL_SPAWN_OK);
    CHECK(1567, keel_vscope_spawn(scope, fail_scope_child, test) == KEEL_SPAWN_OK); observe_park(&test->owner_parked); CHECK(1569, keel_vscope_join(scope) == 503);
    observe_park(NULL); CHECK(1571, test_load(&test->child_exited)); CHECK(1572, !keel_cancel_is_canceled(&test->root));
    CHECK(1573, keel_vscope_spawn(scope, fail_scope_child, test) == KEEL_SPAWN_SHUTTING_DOWN); keel_vscope_destroy(scope); test_store(&test->owner_exited, true); }
SCOPED_TASK(increment_scope_child) {
    UNUSED_SCOPE_METADATA; TEST_ATOMIC(int)* calls = arg; test_fetch_add(calls, 1);
    return 0; }

static int legacy_scope_child(keel_cancel_state_t* cancel, void* arg, int64_t* result) {
    *result = *(int*)arg;
    return keel_cancel_is_canceled(cancel) ? -1 : (int)*result;
}

static void test_legacy_scope_outcomes(void) {
    keel_task_scope_group_t scope;
    int failure = 27;
    int success = 0;
    keel_task_scope_group_init(&scope, NULL, 0);
    CHECK(3201, keel_task_scope_spawn(&scope, legacy_scope_child, &failure) == 0);
    CHECK(3202, keel_task_scope_spawn(&scope, legacy_scope_child, &success) == 1);
    CHECK(3203, keel_task_scope_join_all(&scope) == failure);
    CHECK(3204, scope.first_error == failure && scope.error_count == 1 && scope.fail_fast_triggered);
    CHECK(3205, scope.tasks[0].finished && scope.tasks[0].status == failure && scope.tasks[0].result == failure);
    CHECK(3206, scope.tasks[1].finished && scope.tasks[1].status == -1);

    keel_task_scope_group_init(&scope, NULL, 0);
    CHECK(3207, keel_task_scope_spawn(&scope, legacy_scope_child, &failure) == 0);
    CHECK(3208, keel_task_scope_spawn(&scope, legacy_scope_child, &success) == 1);
    CHECK(3209, keel_task_scope_spawn(&scope, legacy_scope_child, &success) == 2);
    size_t winner = SIZE_MAX;
    int64_t result = -1;
    CHECK(3210, keel_task_scope_race(&scope, &winner, &result) == 0 && winner == 1 && result == 0);
    CHECK(3211, scope.tasks[2].finished && scope.tasks[2].status == -1);
}

static void join_failures_after_cancel(void* arg) {
    keel_vscope_t* scope = keel_vscope_create_local(arg, NULL, 0);
    CHECK(3220, scope);
    int64_t scope_handle = (int64_t)(intptr_t)scope;
    int64_t before = keel_cold_err_live_count();
    keel_cold_err_t first = keel_cold_err_new("FIRST_FAILURE", "first child failed", 1);
    keel_cold_err_t second_error = keel_cold_err_new("SECOND_FAILURE", "second child failed", 2);
    CHECK(3221, first && second_error);
    keel_vthread_scope_record_error(scope_handle, first, false);
    keel_vthread_scope_record_error(scope_handle, second_error, false);

    keel_task_cancel_current();
    CHECK(3222, keel_task_is_canceled());
    keel_cold_err_t error = keel_vthread_scope_join_error(scope_handle);
    keel_vscope_destroy(scope);
    CHECK(3223, error && keel_cold_err_live_count() == before + 1);
    CHECK(3224, strcmp(keel_cold_err_code(error), "TASK_FAILED") == 0);
    CHECK(3225, keel_cold_err_cause_count(error) == 2);
    CHECK(3226, keel_cold_err_has_code(error, "FIRST_FAILURE"));
    CHECK(3227, keel_cold_err_has_code(error, "SECOND_FAILURE"));
    keel_cold_err_free(error);
    CHECK(3228, keel_cold_err_live_count() == before);
}

static void test_canceled_scope_join_error(void) {
    LOCAL(3229, local, 0);
    SPAWN_LOCAL(3230, local, join_failures_after_cancel, local);
    LOCAL_IDLE(3231, local, after(5 * second));
    keel_local_sched_destroy(local);
}

typedef struct { keel_ws_sched_t* ws; keel_completion_t canceled; bool cleaned, joined; } ScopeDeadlineTest;
static int deadline_scope_child(keel_cancel_state_t* cancel, void* ctx, int64_t* out) {
    (void)out; ScopeDeadlineTest* child_state = ctx; keel_cancel_subscription_t* sub = keel_cancel_subscribe(cancel, signal_completion, &child_state->canceled);
    CHECK(1652, sub);
    uint64_t shield = keel_cancel_shield_enter(5 * second);
    WAIT_EVENT(1652, &child_state->canceled, 0);
    keel_cancel_shield_leave(shield);
    CHECK(1652, keel_cancel_is_canceled(cancel));
    keel_cancel_unsubscribe(sub); keel_coro_yield();
    CHECK(1656, !child_state->joined); child_state->cleaned = true;
    return 0; }
static void join_deadline_scope(void* arg) { ScopeDeadlineTest* state = arg;
    keel_vscope_t* scope = keel_vscope_create_ws(state->ws, NULL, after(second / 5));
    CHECK(1660, scope && keel_vscope_spawn(scope, deadline_scope_child, arg) == KEEL_SPAWN_OK); CHECK(1661, keel_vscope_join(scope) == -2 && state->cleaned);
    state->joined = true; keel_vscope_destroy(scope); }

static void test_scope_deadlines(void) { LOCAL(1622, local, 0);
    CANCEL_TOKEN(parent, 1); TEST_ATOMIC(int) calls = 0; keel_task_scope_group_t legacy; keel_task_scope_group_init(&legacy, &parent, 0);
    CHECK(1628, keel_task_scope_spawn(&legacy, increment_scope_child, &calls) == -1 && legacy.task_count == 0);
    keel_vscope_t* expired = keel_vscope_create_local(local, &parent, 0);
    CHECK(1631, expired && keel_vscope_spawn(expired, increment_scope_child, &calls) == KEEL_SPAWN_TIMED_OUT &&
          keel_vscope_join(expired) == -2 && test_load(&calls) == 0);
    keel_vscope_destroy(expired); WS(0, ws, 1); ScopeDeadlineTest test = {.ws = ws};
    CHECK(1665, keel_local_sched_spawn(local, join_deadline_scope, &test) == KEEL_SPAWN_OK &&
          keel_local_sched_wait_idle(local, after(5 * second)) && test.joined);
    keel_ws_sched_destroy(ws);
    keel_local_sched_destroy(local); }
static void test_scope_exit_races(void) { WS(1673, ws, 4);
    TEST_ATOMIC(int) finished = 0;
    for (int round = 0; round < 250; ++round) {
        keel_vscope_t* scope = keel_vscope_create_ws(ws, NULL, 0); CHECK(1677, scope && keel_vscope_spawn(scope, increment_scope_child, &finished) == KEEL_SPAWN_OK);
        CHECK(1679, keel_vscope_join(scope) == 0 && test_load(&finished) == round + 1); keel_vscope_destroy(scope); }
    WS_IDLE(1682, ws, after(5 * second)); keel_ws_sched_destroy(ws); }
SCOPED_TASK(supervised_background) {
    UNUSED_SCOPE_OUTPUT; ScopeTest* test = arg; CHECK(1701, keel_cancel_current() == cancel && !cancel->parent && !keel_cancel_is_canceled(cancel));
    observe_park(&test->child_parked); CHECK(1704, keel_shutdown_wait(&test->never_triggered, cancel, after(30 * second)) == KEEL_SYNC_WAIT_CANCELED); observe_park(NULL);
    keel_completion_signal(&test->child_canceled); WAIT_EVENT(1708, &test->allow_exit, after(5 * second)); test_store(&test->child_exited, true);
    return -1; }
SCOPED_TASK(adopt_from_scope) {
    UNUSED_SCOPE_METADATA; ScopeTest* test = arg; CHECK(1716, keel_vsupervisor_adopt(test->supervisor, supervised_background, test) == KEEL_SPAWN_OK);
    return 0; }
static void supervise_background(void* arg) { ScopeTest* test = arg;
    test->supervisor = keel_vsupervisor_create_ws(test->ws, 1);
    CHECK(1725, test->supervisor); keel_vscope_t* scope = make_scope(test, NULL, 0);
    CHECK(1728, scope && keel_vscope_spawn(scope, adopt_from_scope, test) == KEEL_SPAWN_OK); CHECK(1730, keel_vscope_join(scope) == 0); keel_vscope_destroy(scope);
    CHECK(1732, wait_for_event(&test->child_parked, after(5 * second)) && !keel_completion_is_done(&test->child_canceled));
    CHECK(1734, keel_vsupervisor_adopt(test->supervisor, supervised_background, test) == KEEL_SPAWN_OVERLOADED); observe_park(&test->owner_parked);
    keel_vsupervisor_drain(test->supervisor); observe_park(NULL); CHECK(1740, test_load(&test->child_exited));
    CHECK(1741, keel_vsupervisor_adopt(test->supervisor, supervised_background, test) == KEEL_SPAWN_SHUTTING_DOWN); keel_vsupervisor_destroy(test->supervisor);
    test_store(&test->owner_exited, true); }
static void release_scope_child(void* arg) { ScopeTest* test = arg;
    WAIT_EVENT(test->detached ? 1763 : 1597, &test->child_canceled, after(5 * second));
    if (test->detached) WAIT_EVENT(1765, &test->owner_parked, after(5 * second));
    CHECK(test->detached ? 1767 : 1599, !test_load(&test->owner_exited)); keel_completion_signal(&test->allow_exit); }
static void test_scope_cleanup(bool detached) {
    for (int mode = 0; mode < 2; ++mode) {
        const bool pinned = mode == 0; ScopeTest test = {.detached = detached};
        if (pinned) test.local = keel_local_sched_create(0);
        // Keep the optional local owner, with a pool for blocking descendants.
        test.ws = keel_ws_sched_create(4, 0);
        CHECK(detached ? 1752 : 1584, (!pinned || test.local) && test.ws);
        if (!detached) {
            test.channel = keel_mpmc_chan_create(1); CHECK(1586, test.channel); keel_cancel_init(&test.root, NULL, after(30 * second)); }
        if (detached) keel_shutdown_init(&test.never_triggered);
        keel_os_thread_fn_t owner = detached ? supervise_background : join_scope_children;
        keel_spawn_err_t spawned = pinned ? keel_local_sched_spawn(test.local, owner, &test)
                                          : keel_ws_sched_spawn(test.ws, owner, &test);
        CHECK(detached ? 1760 : 1595, spawned == KEEL_SPAWN_OK); keel_os_thread_t thread = start_thread(release_scope_child, &test);
        bool idle = pinned ? keel_local_sched_wait_idle(test.local, after(10 * second))
                           : keel_ws_sched_wait_idle(test.ws, after(10 * second));
        CHECK(detached ? 1772 : 1604, idle && test_load(&test.owner_exited)); keel_os_thread_join(thread);
        WS_IDLE(0, test.ws, after(5 * second));
        keel_task_stats_t stats = keel_ws_sched_stats(test.ws);
        const uint64_t tasks = (detached ? 3 : 4) - pinned;
        CHECK(detached ? 1775 : 1607, stats.spawned_total == tasks && stats.completed_total == tasks && stats.active_tasks == 0);
        if (pinned) CHECK(0, keel_local_sched_stats(test.local).completed_total == 1);
        keel_local_sched_destroy(test.local);
        keel_ws_sched_destroy(test.ws);
        if (!detached) keel_mpmc_chan_destroy(test.channel);
    }
}

static void test_mpmc_wait_op_arm(void) { CHANNEL(1784, buffered, 1);
    TRY_SEND(1785, buffered, 11); WAIT_OP(1787, op); keel_carrier_wait_node_t node = {0}; int64_t value = -1; keel_wait_status_t status = KEEL_SYNC_WAIT_CLOSED;
    CHECK(1791, keel_mpmc_chan_wait_op_arm_recv(buffered, &op, &node, &value, &status) && status == KEEL_WAIT_OK && value == 11);
    CHECK(1794, keel_mpmc_chan_wait_op_arm_send(buffered, 12, &op, &node, &status) && status == KEEL_WAIT_OK); CHECK_RECV(1797, buffered, value, 12);
    keel_wait_op_destroy(&op); keel_mpmc_chan_destroy(buffered); CHANNEL(1803, channel, 0); CHECK(1804, keel_wait_op_init(&op));
    keel_carrier_wait_node_t rendezvous = {0}; value = 0;
    CHECK(1807, !keel_mpmc_chan_wait_op_arm_recv(channel, &op, &rendezvous, &value, &status) && status == KEEL_WAIT_PENDING);
    BlockingChannelOp peer = {.channel = channel, .value = 42, .assertion = 1811}; keel_os_thread_t sender = start_thread(run_blocking_channel_op, &peer);
    CHECK(1814, keel_wait_op_park(&op, (uint64_t)after(5 * second)) == KEEL_WAIT_COMPLETED && value == 42); keel_mpmc_chan_wait_op_cancel_recv(channel, &op, &rendezvous);
    keel_os_thread_join(sender); keel_wait_op_destroy(&op); CHECK(1821, keel_wait_op_init(&op)); keel_carrier_wait_node_t cancelled = {0}; value = 0;
    CHECK(1824, !keel_mpmc_chan_wait_op_arm_recv(channel, &op, &cancelled, &value, &status)); keel_mpmc_chan_wait_op_cancel_recv(channel, &op, &cancelled);
    CHECK(1827, keel_wait_op_park(&op, (uint64_t)after(second)) == KEEL_WAIT_CANCELED); keel_wait_op_destroy(&op); CHECK(1831, keel_wait_op_init(&op));
    keel_carrier_wait_node_t send_node = {0}; CHECK(1833, !keel_mpmc_chan_wait_op_arm_send(channel, 77, &op, &send_node, &status));
    peer = (BlockingChannelOp){.channel = channel, .expected = 77, .assertion = 1837, .receive = true};
    keel_os_thread_t receiver = start_thread(run_blocking_channel_op, &peer); PARK_COMPLETED(1841, &op, after(5 * second));
    keel_mpmc_chan_wait_op_cancel_send(channel, &op, &send_node); keel_os_thread_join(receiver); keel_wait_op_destroy(&op); keel_mpmc_chan_destroy(channel); }
static void test_buffered_direct_handoff_fifo(void) { CHANNEL(1851, channel, 4);
    keel_completion_t parked[2] = {0}; BlockingChannelOp receivers[2]; keel_os_thread_t threads[2];
    for (int i = 0; i < 2; ++i) {
        receivers[i] = (BlockingChannelOp){.channel = channel, .parked = &parked[i], .value = -1, .receive = true};
        threads[i] = start_thread(run_blocking_channel_op, &receivers[i]); WAIT_EVENT(i == 0 ? 1872 : 1875, &parked[i], after(second)); }
    TRY_SEND(1877, channel, 10); TRY_SEND(1878, channel, 20); join_threads(threads, ARRAY_COUNT(threads));
    CHECK(1881, test_load(&receivers[0].status) == KEEL_WAIT_OK && receivers[0].value == 10 &&
          test_load(&receivers[1].status) == KEEL_WAIT_OK && receivers[1].value == 20);
    keel_wait_op_t canceled_op; keel_wait_status_t status = KEEL_SYNC_WAIT_CLOSED; CHECK(1887, keel_wait_op_init(&canceled_op));
    keel_carrier_wait_node_t canceled_node = {0}; int64_t canceled_value = -1;
    CHECK(1890, !keel_mpmc_chan_wait_op_arm_recv(channel, &canceled_op, &canceled_node, &canceled_value, &status));
    CHECK(1893, keel_wait_op_try_complete(&canceled_op, KEEL_WAIT_CANCELED, KEEL_WAIT_NO_ARM, 0));
    CHECK(1896, keel_mpmc_chan_try_send(channel, 30) && keel_mpmc_chan_try_send(channel, 31));
    CHECK(1898, atomic_load_explicit(&canceled_node.done, memory_order_acquire) == 1); int64_t value = -1;
    CHECK(1901, keel_mpmc_chan_try_recv(channel, &value) && value == 30 && keel_mpmc_chan_try_recv(channel, &value) && value == 31);
    keel_mpmc_chan_wait_op_cancel_recv(channel, &canceled_op, &canceled_node); keel_wait_op_destroy(&canceled_op); WAIT_OP(1908, third);
    keel_carrier_wait_node_t third_node = {0}; int64_t third_value = -1;
    CHECK(1911, !keel_mpmc_chan_wait_op_arm_recv(channel, &third, &third_node, &third_value, &status)); TRY_SEND(1913, channel, 40);
    CHECK(1914, keel_wait_op_park(&third, (uint64_t)after(second)) == KEEL_WAIT_COMPLETED && third_value == 40);
    CHECK(1917, atomic_load_explicit(&third_node.done, memory_order_acquire) == 1); keel_mpmc_chan_wait_op_cancel_recv(channel, &third, &third_node);
    keel_wait_op_destroy(&third); keel_mpmc_chan_destroy(channel); }
typedef struct { keel_wait_gate_t gate; TEST_ATOMIC(int) owned; TEST_ATOMIC(bool) overlap; } WaitGateTest;
static void contend_wait_gate(void* arg) { WaitGateTest* test = arg;
    for (int j = 0; j < 20000; ++j) {
        keel_wait_gate_lock(&test->gate);
        if (test_fetch_add(&test->owned, 1) != 0) test_store(&test->overlap, true);
        test_fetch_sub(&test->owned, 1); keel_wait_gate_unlock(&test->gate); }
}
static void test_wait_gate_contention(void) { WaitGateTest test = {0};
    keel_wait_gate_init(&test.gate); CHECK(1990, keel_wait_gate_trylock(&test.gate)); CHECK(1991, !keel_wait_gate_trylock(&test.gate)); keel_wait_gate_unlock(&test.gate);
    keel_os_thread_t workers[8];
    for (int i = 0; i < 8; ++i) workers[i] = start_thread(contend_wait_gate, &test);
    join_threads(workers, ARRAY_COUNT(workers)); CHECK(2008, !test_load(&test.overlap)); keel_wait_gate_destroy(&test.gate); }
typedef struct { keel_mpmc_chan_t* channel;
    bool race; int64_t sent, received; keel_wait_op_t recv_op, send_op; keel_carrier_wait_node_t recv_node, send_node; keel_wait_status_t recv_status, send_status;
    TestSemaphore receiver_armed, sender_go, start;
} RendezvousRetire;
static void retire_receiver(void* arg) { RendezvousRetire* test = arg;
    CHECK(test->race ? 2075 : 2027, keel_wait_op_init(&test->recv_op));
    if (test->race) CHECK(0, test_semaphore_wait(&test->start, 0));
    bool complete = keel_mpmc_chan_wait_op_arm_recv(test->channel, &test->recv_op, &test->recv_node, &test->received, &test->recv_status);
    if (!test->race) {
        CHECK(2028, !complete); test_semaphore_post(&test->receiver_armed); }
    if (!complete)
        PARK_COMPLETED(test->race ? 2080 : 2032, &test->recv_op, after(5 * second));
    if (test->race) CHECK(2084, test->received == test->sent);
    keel_mpmc_chan_wait_op_cancel_recv(test->channel, &test->recv_op, &test->recv_node); keel_wait_op_destroy(&test->recv_op); }
static void retire_sender(void* arg) { RendezvousRetire* test = arg;
    if (!test->race) CHECK(0, test_semaphore_wait(&test->sender_go, 0));
    CHECK(test->race ? 2090 : 2040, keel_wait_op_init(&test->send_op));
    if (test->race) CHECK(0, test_semaphore_wait(&test->start, 0));
    if (!keel_mpmc_chan_wait_op_arm_send(test->channel, test->sent, &test->send_op, &test->send_node, &test->send_status))
        PARK_COMPLETED(test->race ? 2095 : 2046, &test->send_op, after(5 * second));
    keel_mpmc_chan_wait_op_cancel_send(test->channel, &test->send_op, &test->send_node); keel_wait_op_destroy(&test->send_op); }
static void test_mpmc_arm_rendezvous_retire(void) { CHANNEL(2015, channel, 0);
    /* Queue the receiver first, then race both registrations in a second run. */
    for (int mode = 0; mode < 2; ++mode) {
        const bool race = mode != 0;
        for (int round = 1; round <= (race ? 2000 : 1000); ++round) {
            RendezvousRetire test = { .channel = channel, .race = race, .sent = round, .received = -1, .recv_status = KEEL_SYNC_WAIT_CLOSED,
                .send_status = KEEL_SYNC_WAIT_CLOSED, };
            TestSemaphore* first = race ? &test.start : &test.receiver_armed; test_semaphore_init(first);
            if (!race) test_semaphore_init(&test.sender_go);
            keel_os_thread_t receiver = start_thread(retire_receiver, &test); keel_os_thread_t sender = start_thread(retire_sender, &test);
            if (race) {
                test_semaphore_post(&test.start); test_semaphore_post(&test.start);
            } else {
                CHECK(0, test_semaphore_wait(&test.receiver_armed, 0)); test_semaphore_post(&test.sender_go); }
            keel_os_thread_join(receiver); keel_os_thread_join(sender);
            if (!race) test_semaphore_destroy(&test.sender_go);
            test_semaphore_destroy(first);
            if (!race) {
                CHECK(2057, test.received == round); CHECK(2059, test.recv_status == KEEL_WAIT_PENDING); }
        }
    }
    keel_mpmc_chan_destroy(channel); }
typedef struct { keel_mpmc_chan_t* channel;
    keel_completion_t select_parked, select_done, sender_parked, sender_done, cleanup_done; int64_t deadline;
    keel_wait_status_t select_status, send_status, cleanup_status; size_t winner; int64_t first, second, cleanup;
} ReservedSelectTest;
static void reserved_select_receiver(void* arg) { ReservedSelectTest* test = arg;
    keel_select_arm_t arms[2] = {SELECT_RECV(test->channel, &test->first), SELECT_RECV(test->channel, &test->second)}; observe_park(&test->select_parked);
    test->select_status = keel_select_wait(arms, 2, NULL, test->deadline, &test->winner); observe_park(NULL);
    CHECK(2136, test->select_status == KEEL_WAIT_OK && (test->winner == 0 || test->winner == 1)); keel_completion_signal(&test->select_done); }
static void reserved_select_sender(void* arg) { ReservedSelectTest* test = arg;
    observe_park(&test->sender_parked); test->send_status = keel_mpmc_chan_send_wait(test->channel, 7, NULL, test->deadline); observe_park(NULL);
    CHECK(2146, test->send_status == KEEL_WAIT_OK); keel_completion_signal(&test->sender_done); }
static void reserved_select_cleanup_receiver(void* arg) { ReservedSelectTest* test = arg;
    test->cleanup_status = keel_mpmc_chan_recv_wait(test->channel, &test->cleanup, NULL, test->deadline);
    CHECK(2154, test->cleanup_status == KEEL_WAIT_OK && test->cleanup == 7); keel_completion_signal(&test->cleanup_done); }
static void test_reserved_select_group(bool commit) {
    ReservedSelectTest test = { .channel = keel_mpmc_chan_create_with_permits(0), .first = -1, .second = -1, .cleanup = -1,
        .winner = KEEL_WAIT_NO_ARM, .select_status = KEEL_SYNC_WAIT_CLOSED, .send_status = KEEL_SYNC_WAIT_CLOSED,
        .cleanup_status = KEEL_SYNC_WAIT_CLOSED, };
    test.deadline = after(5 * second); CHECK(2165, test.channel); WS(2171, scheduler, 2); SPAWN_WS(2172, scheduler, reserved_select_receiver, &test);
    WAIT_EVENT(2174, &test.select_parked, test.deadline); CHECK(2176, keel_mpmc_chan_reserve_wait(test.channel, NULL, test.deadline) == KEEL_WAIT_OK);
    SPAWN_WS(2179, scheduler, reserved_select_sender, &test); WAIT_EVENT(2181, &test.sender_parked, test.deadline);
    CHECK(2183, !keel_completion_is_done(&test.select_done)); keel_mpmc_chan_finish_permit(test.channel, commit, commit ? 42 : 0);
    if (commit) WAIT_EVENT(2188, &test.select_done, test.deadline);
    else CHECK(2203, wait_for_event(&test.select_done, test.deadline) && wait_for_event(&test.sender_done, test.deadline));
    const int64_t received = test.winner == 0 ? test.first : test.second; const int64_t untouched = test.winner == 0 ? test.second : test.first;
    CHECK(commit ? 2192 : 2208, received == (commit ? 42 : 7) && untouched == -1);
    if (commit) {
        CHECK(2194, !keel_completion_is_done(&test.sender_done)); SPAWN_WS(2196, scheduler, reserved_select_cleanup_receiver, &test);
        CHECK(2198, wait_for_event(&test.cleanup_done, test.deadline) && wait_for_event(&test.sender_done, test.deadline)); }
    WS_IDLE(2211, scheduler, test.deadline); keel_ws_sched_destroy(scheduler); keel_mpmc_chan_destroy(test.channel); }
typedef struct { keel_mpmc_chan_t* channel; keel_carrier_wait_node_t node; TestSemaphore armed; TEST_ATOMIC(bool) done; } ReservedSender;
static void run_reserved_sender(void* arg) { ReservedSender* test = arg;
    keel_wait_op_t send_op; keel_wait_status_t send_status = KEEL_WAIT_PENDING; CHECK(2241, keel_wait_op_init(&send_op));
    CHECK(2242, !keel_mpmc_chan_wait_op_arm_send(test->channel, 7, &send_op, &test->node, &send_status)); test_semaphore_post(&test->armed);
    PARK_COMPLETED(2246, &send_op, after(5 * second)); test_store(&test->done, true); keel_mpmc_chan_wait_op_cancel_send(test->channel, &send_op, &test->node);
    keel_wait_op_destroy(&send_op); }
static keel_os_thread_t start_reserved_sender(ReservedSender* test) { keel_os_thread_t sender = start_thread(run_reserved_sender, test);
    CHECK(2252, test_semaphore_wait(&test->armed, (uint64_t)after(5 * second)));
    return sender; }
static void test_reserved_select_registration_order(void) {
    for (int mode = 0; mode < 2; ++mode) {
        const bool sender_first = mode == 0; keel_mpmc_chan_t* channel = keel_mpmc_chan_create_with_permits(0); CHECK(2224, channel); WAIT_OP(2226, recv_op);
        keel_carrier_wait_node_t first_node = {0}, second_node = {0}; keel_wait_status_t status = KEEL_WAIT_PENDING; int64_t first = -1, second_value = -1, drained = -1;
        ReservedSender test = {.channel = channel}; test_semaphore_init(&test.armed); keel_os_thread_t sender = {0};
        CHECK(2233, !keel_mpmc_chan_wait_op_arm_recv(channel, &recv_op, &first_node, &first, &status));
        CHECK(2235, keel_mpmc_chan_reserve_wait(channel, NULL, after(5 * second)) == KEEL_WAIT_OK);
        if (sender_first) sender = start_reserved_sender(&test);
        CHECK(2256, !keel_mpmc_chan_wait_op_arm_recv(channel, &recv_op, &second_node, &second_value, &status));
        if (!sender_first) sender = start_reserved_sender(&test);
        keel_wait_gate_lock(&recv_op.gate); CHECK(2263, keel_wait_op_outcome(&recv_op) == KEEL_WAIT_PENDING); keel_wait_gate_unlock(&recv_op.gate); CHECK(2265, !test_load(&test.done));
        CHECK(2266, first == -1 && second_value == -1); keel_mpmc_chan_finish_permit(channel, true, 42);
        CHECK(2269, keel_wait_op_park(&recv_op, (uint64_t)after(5 * second)) == KEEL_WAIT_COMPLETED && ((first == 42 && second_value == -1) ||
              (first == -1 && second_value == 42)));
        keel_mpmc_chan_wait_op_cancel_recv(channel, &recv_op, &first_node); keel_mpmc_chan_wait_op_cancel_recv(channel, &recv_op, &second_node);
        CHECK(2275, keel_mpmc_chan_recv_wait(channel, &drained, NULL, after(5 * second)) == KEEL_WAIT_OK && drained == 7); keel_os_thread_join(sender);
        test_semaphore_destroy(&test.armed); CHECK(2279, test_load(&test.done)); keel_wait_op_destroy(&recv_op); keel_mpmc_chan_destroy(channel); }
}
typedef struct { keel_mpmc_chan_t* channel; int64_t reactor; keel_exec_rec_t* exec; keel_completion_t parking; } StickyCancelTest;
static int64_t trap_in_shield(void* arg) {
    (void)arg; keel_cancel_shield_enter(second); CHECK(2294, !keel_task_is_canceled()); keel_trap("trap in cancellation shield");
    return 0; }
static void sticky_cancel_task(void* arg) { StickyCancelTest* test = arg;
    test->exec = keel_task_current_exec(); CHECK(2302, test->exec && !keel_task_is_canceled()); observe_park(&test->parking); int64_t value = -1;
    CHECK(2305, keel_mpmc_chan_recv_wait(test->channel, &value, NULL, 0) == KEEL_SYNC_WAIT_CANCELED && value == -1); observe_park(NULL); keel_task_cancel_current();
    CHECK(2309, keel_task_is_canceled()); TRY_SEND(2311, test->channel, 41);
    CHECK(2312, keel_mpmc_chan_recv_wait(test->channel, &value, NULL, 0) == KEEL_SYNC_WAIT_CANCELED); keel_abi_select_arm_t arm = ABI_RECV(test->channel);
    int64_t status = -1; CHECK(2316, keel_abi_select_wait_inline_ex(&arm, 1, &value, &status) == -1 && status == KEEL_SYNC_WAIT_CANCELED && value == -1);
    keel_carrier_waker_t waker = keel_coro_arm_waker(); CHECK(2320, waker.target && !keel_coro_park_interruptible(waker, 0)); keel_coro_disarm_waker(waker);
    keel_waker_release(waker); CHECK(2323, keel_io_reactor_sleep_ns(test->reactor, second) == KEEL_IO_CANCELED); uint64_t outer = keel_cancel_shield_enter(second);
    CHECK(2327, !keel_task_is_canceled() && keel_mpmc_chan_recv_wait(test->channel, &value, NULL, 0) == KEEL_WAIT_OK && value == 41 &&
          keel_io_reactor_sleep_ns(test->reactor, 1000000) == KEEL_IO_OK);
    uint64_t nested = keel_cancel_shield_enter(3000000);
    CHECK(2332, keel_mpmc_chan_recv_wait(test->channel, &value, NULL, 0) == KEEL_SYNC_WAIT_TIMED_OUT &&
          keel_io_reactor_sleep_ns(test->reactor, second) == KEEL_IO_WOULD_BLOCK);
    keel_cancel_shield_leave(nested); CHECK(2336, !keel_task_is_canceled()); keel_cancel_shield_leave(outer); CHECK(2338, keel_task_is_canceled());
    CHECK(2340, !keel_rt_isolate_call(trap_in_shield, NULL, NULL, NULL, NULL, NULL) && keel_task_is_canceled()); }
static void cancel_parked_sleep(void* arg) { StickyCancelTest* test = arg;
    test->exec = keel_task_current_exec(); observe_park(&test->parking); CHECK(2348, keel_io_reactor_sleep_ns(test->reactor, 10 * second) == KEEL_IO_CANCELED);
    observe_park(NULL); }

static void test_sticky_cancel_and_shields(void) { keel_ws_sched_t* scheduler = keel_ws_sched_create(2, 0);
    StickyCancelTest test = {0}; test.channel = keel_mpmc_chan_create(1); test.reactor = keel_io_reactor_create(); CHECK(2356, scheduler && test.channel && test.reactor);
    const keel_os_thread_fn_t tasks[] = {sticky_cancel_task, cancel_parked_sleep};
    for (size_t i = 0; i < ARRAY_COUNT(tasks); ++i) {
        keel_completion_init(&test.parking); SPAWN_WS(2359, scheduler, tasks[i], &test); WAIT_EVENT(2361, &test.parking, after(5 * second));
        keel_task_cancel_exec(test.exec); WS_IDLE(2364, scheduler, after(5 * second)); }
    keel_ws_sched_destroy(scheduler); keel_io_reactor_destroy(test.reactor); keel_mpmc_chan_destroy(test.channel); }
typedef struct { keel_cancel_state_t token; keel_cancel_subscription_t* subscription; keel_exec_rec_t* exec; TEST_ATOMIC(int) hits; } SubscriptionProbe;
static void subscribe_from_task(void* arg) { SubscriptionProbe* state = arg;
    state->exec = keel_task_current_exec(); state->subscription = keel_cancel_subscribe(&state->token, count_cancel, &state->hits); }
static void test_cancel_subscription_outlives_task(void) { SubscriptionProbe probe = {0};
    keel_cancel_init(&probe.token, NULL, 0); keel_local_sched_t* scheduler = keel_local_sched_create(1);
    CHECK(2385, scheduler && keel_local_sched_spawn(scheduler, subscribe_from_task, &probe) == KEEL_SPAWN_OK &&
          keel_local_sched_wait_idle(scheduler, after(5 * second)));
    keel_local_sched_destroy(scheduler); CHECK(2388, probe.exec && probe.subscription); keel_task_cancel_exec(probe.exec); CHECK(2390, test_load(&probe.hits) == 1);
    keel_cancel_unsubscribe(probe.subscription); }
typedef struct { keel_cancel_source_t sources[3];
    keel_completion_t parking; keel_exec_rec_t* exec; keel_carrier_waker_t waker; TEST_ATOMIC(size_t) notified;
} TriggerProbe;
static void notify_trigger_probe(void* arg) { TriggerProbe* state = arg;
    if (test_fetch_add(&state->notified, 1) + 1 == ARRAY_COUNT(state->sources)) keel_waker_wake(state->waker);
}
static void park_after_triggering_token(void* arg) { TriggerProbe* state = arg;
    state->exec = keel_task_current_exec(); keel_cancel_state_t* current = keel_cancel_current(); CHECK(2407, current); keel_cancel_trigger(current);
    CHECK(2409, keel_cancel_is_canceled(current) && !keel_task_is_canceled()); const keel_current_carrier_t carrier = keel_current_carrier();
    state->waker = carrier.hooks->arm(carrier.carrier); CHECK(2414, state->waker.target); keel_cancel_subscription_t* subscriptions[3] = {0};
    for (size_t i = 0; i < ARRAY_COUNT(state->sources); ++i) {
        keel_cancel_source_init(&state->sources[i]); subscriptions[i] = keel_cancel_subscribe(keel_cancel_source_token(&state->sources[i]), notify_trigger_probe, state);
        CHECK(2423, subscriptions[i]); }
    observe_park(&state->parking); bool woke = carrier.hooks->park(carrier.carrier, state->waker, after(5 * second)); observe_park(NULL);
    CHECK(2428, woke && keel_task_is_canceled());
    for (size_t i = 0; i < ARRAY_COUNT(subscriptions); ++i) keel_cancel_unsubscribe(subscriptions[i]);
    carrier.hooks->disarm(carrier.carrier, state->waker); keel_waker_release(state->waker); TEST_ATOMIC(int) late = 0;
    CHECK(2433, !keel_cancel_subscribe(keel_cancel_source_token(&state->sources[0]), count_cancel, &late) && test_load(&late) == 1); }
static void test_task_cancel_after_triggering_current_token(void) { TriggerProbe probe = {0};
    keel_ws_sched_t* scheduler = keel_ws_sched_create(2, 0);
    CHECK(2438, scheduler && keel_ws_sched_spawn(scheduler, park_after_triggering_token, &probe) == KEEL_SPAWN_OK); WAIT_EVENT(2440, &probe.parking, after(5 * second));
    keel_task_cancel_exec(probe.exec); CHECK(2443, test_load(&probe.notified) == ARRAY_COUNT(probe.sources)); WS_IDLE(2444, scheduler, after(5 * second));
    keel_ws_sched_destroy(scheduler); }
typedef struct { keel_ws_sched_t* scheduler;
    keel_cleanup_reason_t reason; keel_completion_t child_parked, parent_parked, cancel_observed, allow_exit; TEST_ATOMIC(bool) child_done, parent_done; bool outer_defer, outer_errdefer;
} ScopeGuardTest;
SCOPED_TASK(guard_child) {
    UNUSED_SCOPE_METADATA; ScopeGuardTest* test = arg; observe_park(&test->child_parked); keel_wait_status_t status = keel_completion_wait(&test->allow_exit, NULL, 0);
    observe_park(NULL);
    if (test->reason == KEEL_CLEANUP_NORMAL) {
        CHECK(2463, status == KEEL_WAIT_OK && !keel_task_is_canceled());
    } else {
        CHECK(2465, status == KEEL_SYNC_WAIT_CANCELED && keel_task_is_canceled()); keel_completion_signal(&test->cancel_observed);
        uint64_t shield = keel_cancel_shield_enter(5 * second); WAIT_EVENT(2468, &test->allow_exit, 0); keel_cancel_shield_leave(shield);
        CHECK(2471, keel_task_is_canceled()); }
    test_store(&test->child_done, true);
    return 0; }
static void check_guard_drained(void* arg, keel_cleanup_reason_t reason) { ScopeGuardTest* test = arg;
    CHECK(2479, reason == test->reason && test_load(&test->child_done) && !test_load(&test->parent_done)); test->outer_defer = true; }
static void record_scope_errdefer(void* arg, keel_cleanup_reason_t reason) { ScopeGuardTest* test = arg;
    CHECK(2486, reason == test->reason && test_load(&test->child_done)); test->outer_errdefer = true; }
static int64_t run_scope_guard(void* arg) { ScopeGuardTest* test = arg;
    keel_cleanup_node_t* mark = keel_cleanup_top(); keel_cleanup_node_t defer, errdefer; keel_cleanup_push(&defer, KEEL_CLEANUP_KIND_DEFER, check_guard_drained, test);
    keel_cleanup_push(&errdefer, KEEL_CLEANUP_KIND_ERRDEFER, record_scope_errdefer, test); keel_task_scope_guard_t guard;
    CHECK(2497, keel_task_scope_guard_enter_ws(&guard, test->scheduler, 0) &&
          keel_task_scope_guard_spawn(&guard, guard_child, test) == KEEL_SPAWN_OK);
    WAIT_EVENT(2500, &test->child_parked, after(5 * second)); observe_park(&test->parent_parked);
    if (test->reason == KEEL_CLEANUP_TRAP) keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap inside TaskScope");
    if (test->reason == KEEL_CLEANUP_CANCEL) keel_task_cancel_current();
    if (test->reason == KEEL_CLEANUP_NORMAL) CHECK(2508, keel_task_scope_guard_leave(&guard, test->reason) == 0);
    keel_cleanup_unwind_to(mark, test->reason); CHECK(2511, !guard.scope);
    return 7; }
static void scope_guard_parent(void* arg) { ScopeGuardTest* test = arg;
    keel_trap_info_t trap = {0}; int64_t result = 0; bool ok = keel_rt_isolate_call(run_scope_guard, test, NULL, NULL, &result, &trap); observe_park(NULL);
    CHECK(2521, test->reason == KEEL_CLEANUP_TRAP ? !ok && trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && result == 0 : ok && result == 7);
    CHECK(2525, test_load(&test->child_done) && test->outer_defer && !keel_cleanup_top() &&
          test->outer_errdefer == (test->reason != KEEL_CLEANUP_NORMAL) && keel_task_is_canceled() == (test->reason == KEEL_CLEANUP_CANCEL));
    test_store(&test->parent_done, true); }
static void release_guard_child(void* arg) { ScopeGuardTest* test = arg;
    WAIT_EVENT(2540, &test->parent_parked, after(5 * second));
    if (test->reason != KEEL_CLEANUP_NORMAL) WAIT_EVENT(2543, &test->cancel_observed, after(5 * second));
    CHECK(2546, !test_load(&test->parent_done)); keel_completion_signal(&test->allow_exit); }
static void test_task_scope_guard(void) { WS(2534, scheduler, 2);
    const keel_cleanup_reason_t reasons[] = { KEEL_CLEANUP_NORMAL, KEEL_CLEANUP_ERROR, KEEL_CLEANUP_CANCEL, KEEL_CLEANUP_TRAP, };
    for (size_t i = 0; i < ARRAY_COUNT(reasons); ++i) {
        const keel_cleanup_reason_t reason = reasons[i]; ScopeGuardTest test = {.scheduler = scheduler, .reason = reason};
        SPAWN_WS(2537, scheduler, scope_guard_parent, &test); keel_os_thread_t release = start_thread(release_guard_child, &test);
        CHECK(2549, keel_ws_sched_wait_idle(scheduler, after(10 * second)) && test_load(&test.parent_done)); keel_os_thread_join(release); }
    keel_ws_sched_destroy(scheduler); }

/* Only this synchronous, main-thread test installs the unwind callback. The
 * guard lives in the caller, outside the function that executes setjmp, so its
 * fields remain defined when the runtime callback jumps back. */
typedef struct { keel_local_sched_t* scheduler;
    keel_task_scope_guard_t scope;
} NativeUnwindGuard;
static jmp_buf native_unwind_target;
static void jump_from_native_trap(void) {
    longjmp(native_unwind_target, 1); }
static int64_t trap_in_native_scope(void* arg) { NativeUnwindGuard* guard = arg;
    if (setjmp(native_unwind_target) == 0) {
        CHECK(2562, keel_task_scope_guard_enter_local(&guard->scope, guard->scheduler, 0));
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap inside native TaskScope"); abort(); }
    CHECK(2567, !guard->scope.scope && guard->scope.result == -1); CHECK(2569, keel_task_scope_guard_leave(&guard->scope, KEEL_CLEANUP_NORMAL) == -1);
    return 0; }
static void test_task_scope_guard_native_unwind(void) { NativeUnwindGuard guard = {.scheduler = keel_local_sched_create(0)};
    CHECK(2574, guard.scheduler); keel_cleanup_node_t* mark = keel_cleanup_top();
    bool ok = keel_rt_isolate_call_unwind(trap_in_native_scope, &guard, jump_from_native_trap); CHECK(2585, !ok && keel_cleanup_top() == mark);
    keel_local_sched_destroy(guard.scheduler); }

typedef struct {
    keel_mutex_t mutex;
    bool saw_unwinding;
    int entries;
} UnwindGuardProbe;
static UnwindGuardProbe* active_unwind_probe = NULL;

static void unwind_poison_callback(void) {
    active_unwind_probe->entries += 1;
    active_unwind_probe->saw_unwinding = keel_trap_unwinding();
    CHECK(0, keel_mutex_lock(&active_unwind_probe->mutex));
    keel_mutex_unlock(&active_unwind_probe->mutex);
    longjmp(native_unwind_target, 1);
}

static int64_t trap_for_unwind_poison(void* arg) {
    (void)arg;
    if (setjmp(native_unwind_target) == 0) {
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "first panic for unwind poison");
        abort();
    }
    return 0;
}

#if !defined(_WIN32)
static volatile sig_atomic_t double_panic_unwind_entries = 0;

static void unwind_double_panic_callback(void) {
    double_panic_unwind_entries += 1;
    if (double_panic_unwind_entries > 1) _Exit(99);
    if (!keel_trap_unwinding()) _Exit(98);
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "second panic inside unwind");
    _Exit(97);
}

static int64_t trap_for_double_panic(void* arg) {
    (void)arg;
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "first panic before unwind");
    return 0;
}
#endif

static void test_isolate_call_unwind_double_panic_and_poison(void) {
    UnwindGuardProbe probe = {0};
    keel_mutex_init(&probe.mutex);
    active_unwind_probe = &probe;
    bool ok = keel_rt_isolate_call_unwind(trap_for_unwind_poison, &probe, unwind_poison_callback);
    active_unwind_probe = NULL;
    CHECK(0, !ok && probe.entries == 1 && probe.saw_unwinding && atomic_load(&probe.mutex.poisoned));
#if !defined(_WIN32)
    double_panic_unwind_entries = 0;
    pid_t pid = fork();
    CHECK(0, pid >= 0);
    if (pid == 0) {
        (void)keel_rt_isolate_call_unwind(trap_for_double_panic, NULL, unwind_double_panic_callback);
        _Exit(96);
    }
    int status = 0;
    CHECK(0, waitpid(pid, &status, 0) == pid);
    CHECK(0, WIFEXITED(status) && WEXITSTATUS(status) == 101);
#endif
}
typedef struct {
    keel_ws_sched_t* scheduler;
    keel_mutex_t mutex;
    uint64_t first_owner;
    uint64_t second_owner;
    keel_completion_t attempted;
} MutexOwners;

static void mutex_contender(void* arg) {
    MutexOwners* scene = arg;
    keel_completion_signal(&scene->attempted);
    CHECK(2591, keel_mutex_lock(&scene->mutex));
    scene->second_owner = atomic_load(&scene->mutex.owner_task_id_gen);
    keel_mutex_unlock(&scene->mutex);
}

static void mutex_holder(void* arg) {
    MutexOwners* scene = arg;
    CHECK(2592, keel_mutex_lock(&scene->mutex));
    scene->first_owner = atomic_load(&scene->mutex.owner_task_id_gen);
    SPAWN_WS(2593, scene->scheduler, mutex_contender, scene);
    WAIT_EVENT(2594, &scene->attempted, after(5 * second));
    CHECK(2594, scene->second_owner == 0 &&
                atomic_load(&scene->mutex.owner_task_id_gen) == scene->first_owner);
    keel_mutex_unlock(&scene->mutex);
}

static void test_mutex_owners(void) {
    WS(2595, scheduler, 2);
    MutexOwners scene = {.scheduler = scheduler};
    keel_mutex_init(&scene.mutex);
    SPAWN_WS(2596, scheduler, mutex_holder, &scene);
    WS_IDLE(2597, scheduler, after(5 * second));
    CHECK(2597, scene.first_owner && scene.second_owner && scene.first_owner != scene.second_owner &&
                atomic_load(&scene.mutex.owner_task_id_gen) == 0);
    keel_ws_sched_destroy(scheduler);
}

#if !defined(_WIN32)
typedef struct { keel_mutex_t mutex; keel_rwlock_t rwlock; bool observed_lock; } PoisonScene;
static keel_trap_decision_t inspect_locked_trap(void* arg, const keel_trap_info_t* info, bool locked) { PoisonScene* scene = arg;
    CHECK(2598, locked && info->holding_shared_lock && info->kind == KEEL_TRAP_KIND_EXPLICIT_PANIC); test_store(&scene->observed_lock, true);
    return KEEL_TRAP_DECISION_ISOLATE_TASK; }
static void unlock_in_defer(void* arg, keel_cleanup_reason_t reason) { CHECK(2605, reason == KEEL_CLEANUP_TRAP);
    keel_rwlock_write_unlock(arg); }
static int64_t trap_with_shared_locks(void* arg) { PoisonScene* scene = arg;
    CHECK(2611, keel_mutex_lock(&scene->mutex) && keel_rwlock_write_lock(&scene->rwlock)); keel_cleanup_node_t unlock;
    CHECK(2612, atomic_load(&scene->mutex.owner_task_id_gen) != 0);
    keel_cleanup_push(&unlock, KEEL_CLEANUP_KIND_DEFER, unlock_in_defer, &scene->rwlock);
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "panic while writing shared state");
    return 0; }
static void shared_lock_panic_task(void* arg) { keel_rt_isolate_call(trap_with_shared_locks, arg, inspect_locked_trap, arg, NULL, NULL);
    _exit(0); }
typedef struct { PoisonScene* scene; size_t attempt; } PoisonProbe;
static int64_t acquire_poisoned_lock(void* arg) { PoisonProbe* probe = arg;
    if (probe->attempt == 0) return keel_mutex_lock(&probe->scene->mutex);
    if (probe->attempt == 1) return keel_rwlock_read_lock(&probe->scene->rwlock);
    return keel_rwlock_write_lock(&probe->scene->rwlock); }
static void test_shared_lock_auto_poisoning(void) {
    void* memory = mmap(NULL, sizeof(PoisonScene), PROT_READ | PROT_WRITE, MAP_ANONYMOUS | MAP_SHARED, -1, 0); CHECK(2627, memory != MAP_FAILED);
    PoisonScene* scene = memory; test_store(&scene->observed_lock, false); keel_mutex_init(&scene->mutex); keel_rwlock_init(&scene->rwlock); pid_t child = fork();
    CHECK(2633, child >= 0);
    if (child == 0) {
        keel_local_sched_t* scheduler = keel_local_sched_create(1);
        CHECK(2636, scheduler && keel_local_sched_spawn(scheduler, shared_lock_panic_task, scene) == KEEL_SPAWN_OK);
        (void)keel_local_sched_wait_idle(scheduler, after(5 * second)); _exit(0); }
    int status = 0; CHECK(2642, waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 101);
    CHECK(2644, test_load(&scene->observed_lock) && atomic_load(&scene->mutex.poisoned) && atomic_load(&scene->rwlock.poisoned) &&
          atomic_load(&scene->mutex.locked) == 0 && atomic_load(&scene->mutex.owner_task_id_gen) == 0 &&
          atomic_load(&scene->rwlock.state) == 0);
    keel_trap_info_t info = {0};
    for (size_t i = 0; i < 3; ++i) {
        PoisonProbe probe = {scene, i};
        CHECK(2653, !keel_rt_isolate_call(acquire_poisoned_lock, &probe, NULL, NULL, NULL, &info) &&
              info.kind == KEEL_TRAP_KIND_POISONED_LOCK && !info.holding_shared_lock); }
    CHECK(2658, munmap(memory, sizeof(PoisonScene)) == 0); }
#endif

typedef struct {
    keel_rwlock_t* rw;
    keel_rwlock_t* rw2;
    int mode;
} ReadTrapScene;

typedef struct {
    keel_rwlock_t* rw;
    keel_cleanup_reason_t reason;
} ReadCleanupUnwindScene;

static int64_t unwind_read_lock(void* arg) {
    ReadCleanupUnwindScene* scene = arg;
    keel_cleanup_node_t* mark = keel_cleanup_top();
    CHECK(0, keel_rwlock_read_lock(scene->rw));
    CHECK(0, atomic_load(&scene->rw->state) == 1);
    keel_cleanup_unwind_to(mark, scene->reason);
    CHECK(0, keel_cleanup_top() == mark && atomic_load(&scene->rw->state) == 0);
    return 0;
}

static void read_unlock_in_defer(void* arg, keel_cleanup_reason_t reason) {
    CHECK(0, reason == KEEL_CLEANUP_TRAP);
    keel_rwlock_read_unlock((keel_rwlock_t*)arg);
}

static int64_t trap_with_read_lock_scene(void* arg) {
    ReadTrapScene* scene = arg;
    if (scene->mode == 0) {
        CHECK(0, keel_rwlock_read_lock(scene->rw));
        CHECK(0, atomic_load(&scene->rw->state) == 1);
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap holding read lock");
    } else if (scene->mode == 1) {
        CHECK(0, keel_rwlock_read_lock(scene->rw) && keel_rwlock_read_lock(scene->rw));
        CHECK(0, atomic_load(&scene->rw->state) == 2);
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap holding duplicate read locks");
    } else if (scene->mode == 2) {
        CHECK(0, keel_rwlock_read_lock(scene->rw) && keel_rwlock_read_lock(scene->rw2) &&
                 keel_rwlock_read_lock(scene->rw));
        CHECK(0, atomic_load(&scene->rw->state) == 2 && atomic_load(&scene->rw2->state) == 1);
        keel_rwlock_read_unlock(scene->rw2);
        CHECK(0, atomic_load(&scene->rw2->state) == 0);
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap holding nested read locks");
    } else if (scene->mode == 3) {
        CHECK(0, keel_rwlock_read_lock(scene->rw));
        keel_rwlock_read_unlock(scene->rw);
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap after normal read unlock");
    } else if (scene->mode == 4) {
        CHECK(0, keel_rwlock_read_lock(scene->rw));
        keel_cleanup_node_t defer;
        keel_cleanup_push(&defer, KEEL_CLEANUP_KIND_DEFER, read_unlock_in_defer, scene->rw);
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap with defer read unlock");
    } else if (scene->mode == 5) {
        keel_cleanup_node_t defer;
        keel_cleanup_push(&defer, KEEL_CLEANUP_KIND_DEFER, read_unlock_in_defer, scene->rw);
        CHECK(0, keel_rwlock_read_lock(scene->rw));
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap with defer pushed before read lock");
    }
    return 0;
}

typedef struct {
    keel_rwlock_t* rw;
    bool recovered;
} StackfulReadTrapArg;

static void stackful_read_trap_task(void* arg) {
    StackfulReadTrapArg* task = arg;
    keel_cleanup_node_t* mark = keel_cleanup_top();
    keel_trap_info_t info = {0};
    ReadTrapScene scene = {.rw = task->rw, .mode = 1};
    bool ok = keel_rt_isolate_call(trap_with_read_lock_scene, &scene, NULL, NULL, NULL, &info);
    CHECK(0, !ok && info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && !info.holding_shared_lock);
    CHECK(0, keel_cleanup_top() == mark);
    CHECK(0, atomic_load(&task->rw->state) == 0 && !atomic_load(&task->rw->poisoned));
    task->recovered = true;
}

typedef struct {
    keel_rwlock_t* rw;
    TestSemaphore armed;
    bool contended;
    TEST_ATOMIC(bool) done;
} SlReadTrapArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlReadTrapArg* arg;
    keel_cleanup_node_t* mark;
    bool acquired;
} SlReadTrapFrame;

typedef struct {
    keel_task_ctx_t* ctx;
    keel_rwlock_t* rw;
} SlImmediateReadTrapCtx;

static int64_t sl_immediate_read_trap_body(void* raw) {
    SlImmediateReadTrapCtx* c = raw;
    bool a1 = false;
    bool a2 = false;
    CHECK(0, keel_sl_rwlock_read_lock_init(c->ctx, c->rw, &a1) == NULL && a1);
    CHECK(0, keel_sl_rwlock_read_lock_init(c->ctx, c->rw, &a2) == NULL && a2);
    CHECK(0, atomic_load(&c->rw->state) == 2);
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "stackless trap holding read locks");
    return 0;
}

static int32_t sl_read_trap_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlReadTrapFrame* f = (SlReadTrapFrame*)h;
    if (!f->arg->contended) {
        keel_cleanup_node_t* mark = keel_cleanup_top();
        keel_trap_info_t info = {0};
        SlImmediateReadTrapCtx body = {.ctx = ctx, .rw = f->arg->rw};
        bool ok = keel_rt_isolate_call(sl_immediate_read_trap_body, &body, NULL, NULL, NULL, &info);
        CHECK(0, !ok && info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && !info.holding_shared_lock);
        CHECK(0, keel_cleanup_top() == mark);
        CHECK(0, atomic_load(&f->arg->rw->state) == 0 && !atomic_load(&f->arg->rw->poisoned));
        test_store_explicit(&f->arg->done, true, TEST_RELEASE);
        h->resume_fn = NULL;
        h->state = 0xFFFFFFFFu;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    if (h->state == 0) {
        f->mark = keel_cleanup_top();
        keel_coro_frame_hdr_t* child = keel_sl_rwlock_read_lock_init(ctx, f->arg->rw, &f->acquired);
        CHECK(0, child != NULL);
        h->state = 1;
        test_semaphore_post(&f->arg->armed);
        return KEEL_POLL_PENDING;
    }
    CHECK(0, f->acquired && atomic_load(&f->arg->rw->state) == 1);
    keel_cleanup_unwind_to(f->mark, KEEL_CLEANUP_TRAP);
    CHECK(0, atomic_load(&f->arg->rw->state) == 0 && !atomic_load(&f->arg->rw->poisoned));
    CHECK(0, keel_cleanup_top() == f->mark);
    test_store_explicit(&f->arg->done, true, TEST_RELEASE);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_read_trap_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_read_trap_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlReadTrapFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlReadTrapArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_read_trap_resume, sl_read_trap_destroy,
                         "sl_read_trap", sizeof(*f), flags);
    return &f->hdr;
}

static void test_rwlock_read_trap_cleanup(void) {
    /* Every cleanup reason releases a read lock before its record is freed. */
    {
        const keel_cleanup_reason_t reasons[] = {
            KEEL_CLEANUP_NORMAL, KEEL_CLEANUP_CANCEL, KEEL_CLEANUP_ERROR, KEEL_CLEANUP_TRAP,
        };
        for (size_t i = 0; i < ARRAY_COUNT(reasons); ++i) {
            keel_rwlock_t rw;
            keel_rwlock_init(&rw);
            ReadCleanupUnwindScene scene = {.rw = &rw, .reason = reasons[i]};
            CHECK(0, keel_rt_isolate_call(unwind_read_lock, &scene, NULL, NULL, NULL, NULL));
            CHECK(0, atomic_load(&rw.state) == 0 && !atomic_load(&rw.poisoned));
            CHECK(0, keel_rwlock_write_lock(&rw));
            keel_rwlock_write_unlock(&rw);
            CHECK(0, atomic_load(&rw.state) == 0);
        }
    }

    /* 1. Single read lock held across an isolated trap releases and lets a writer acquire. */
    {
        keel_rwlock_t rw;
        keel_rwlock_init(&rw);
        keel_cleanup_node_t* mark = keel_cleanup_top();
        keel_trap_info_t info = {0};
        ReadTrapScene scene = {.rw = &rw, .mode = 0};
        bool ok = keel_rt_isolate_call(trap_with_read_lock_scene, &scene, NULL, NULL, NULL, &info);
        CHECK(0, !ok && info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && !info.holding_shared_lock);
        CHECK(0, keel_cleanup_top() == mark);
        CHECK(0, atomic_load(&rw.state) == 0 && !atomic_load(&rw.poisoned));
        CHECK(0, keel_rwlock_write_lock(&rw));
        CHECK(0, atomic_load(&rw.state) == -1);
        keel_rwlock_write_unlock(&rw);
        CHECK(0, atomic_load(&rw.state) == 0);
    }

    /* 2. Duplicate read locks on the same lock and nested read locks with out-of-order unlock. */
    {
        keel_rwlock_t rw1, rw2;
        keel_rwlock_init(&rw1);
        keel_rwlock_init(&rw2);
        keel_cleanup_node_t* mark = keel_cleanup_top();
        keel_trap_info_t info = {0};

        ReadTrapScene dup = {.rw = &rw1, .mode = 1};
        bool ok = keel_rt_isolate_call(trap_with_read_lock_scene, &dup, NULL, NULL, NULL, &info);
        CHECK(0, !ok && info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && !info.holding_shared_lock);
        CHECK(0, keel_cleanup_top() == mark && atomic_load(&rw1.state) == 0 && !atomic_load(&rw1.poisoned));
        CHECK(0, keel_rwlock_write_lock(&rw1));
        keel_rwlock_write_unlock(&rw1);

        memset(&info, 0, sizeof(info));
        ReadTrapScene nested = {.rw = &rw1, .rw2 = &rw2, .mode = 2};
        ok = keel_rt_isolate_call(trap_with_read_lock_scene, &nested, NULL, NULL, NULL, &info);
        CHECK(0, !ok && info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && !info.holding_shared_lock);
        CHECK(0, keel_cleanup_top() == mark);
        CHECK(0, atomic_load(&rw1.state) == 0 && atomic_load(&rw2.state) == 0);
        CHECK(0, !atomic_load(&rw1.poisoned) && !atomic_load(&rw2.poisoned));
        CHECK(0, keel_rwlock_write_lock(&rw1) && keel_rwlock_write_lock(&rw2));
        keel_rwlock_write_unlock(&rw2);
        keel_rwlock_write_unlock(&rw1);
    }

    /* 3. Normal read unlock (standalone, nested under outer read lock, or in defer) never double-releases. */
    {
        keel_rwlock_t rw;
        keel_rwlock_init(&rw);
        keel_cleanup_node_t* mark = keel_cleanup_top();
        keel_trap_info_t info = {0};

        ReadTrapScene normal = {.rw = &rw, .mode = 3};
        bool ok = keel_rt_isolate_call(trap_with_read_lock_scene, &normal, NULL, NULL, NULL, &info);
        CHECK(0, !ok && !info.holding_shared_lock && atomic_load(&rw.state) == 0 && keel_cleanup_top() == mark);

        CHECK(0, keel_rwlock_read_lock(&rw));
        CHECK(0, atomic_load(&rw.state) == 1);
        memset(&info, 0, sizeof(info));
        ok = keel_rt_isolate_call(trap_with_read_lock_scene, &normal, NULL, NULL, NULL, &info);
        CHECK(0, !ok && !info.holding_shared_lock && atomic_load(&rw.state) == 1);
        keel_rwlock_read_unlock(&rw);
        CHECK(0, atomic_load(&rw.state) == 0 && keel_cleanup_top() == mark);

        memset(&info, 0, sizeof(info));
        ReadTrapScene in_defer = {.rw = &rw, .mode = 4};
        ok = keel_rt_isolate_call(trap_with_read_lock_scene, &in_defer, NULL, NULL, NULL, &info);
        CHECK(0, !ok && !info.holding_shared_lock && atomic_load(&rw.state) == 0 && keel_cleanup_top() == mark);

        /* Defer pushed before read_lock: read cleanup runs first, defer unlock must not underflow. */
        memset(&info, 0, sizeof(info));
        ReadTrapScene defer_before_lock = {.rw = &rw, .mode = 5};
        ok = keel_rt_isolate_call(trap_with_read_lock_scene, &defer_before_lock, NULL, NULL, NULL, &info);
        CHECK(0, !ok && info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && !info.holding_shared_lock);
        CHECK(0, atomic_load(&rw.state) == 0 && !atomic_load(&rw.poisoned) && keel_cleanup_top() == mark);

        /* Unpaired read_unlock must not underflow state to -1. */
        keel_rwlock_read_unlock(&rw);
        CHECK(0, atomic_load(&rw.state) == 0 && !atomic_load(&rw.poisoned));

        /* Nested isolate_call with outer read lock held and inner defer-before-read-lock trap:
         * inner unwind must stop at isolate_call's cleanup_mark and preserve the outer read lock. */
        CHECK(0, keel_rwlock_read_lock(&rw));
        CHECK(0, atomic_load(&rw.state) == 1);
        memset(&info, 0, sizeof(info));
        ok = keel_rt_isolate_call(trap_with_read_lock_scene, &defer_before_lock, NULL, NULL, NULL, &info);
        CHECK(0, !ok && info.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && !info.holding_shared_lock);
        CHECK(0, atomic_load(&rw.state) == 1 && !atomic_load(&rw.poisoned));
        keel_rwlock_read_unlock(&rw);
        CHECK(0, atomic_load(&rw.state) == 0 && !atomic_load(&rw.poisoned) && keel_cleanup_top() == mark);

        CHECK(0, keel_rwlock_write_lock(&rw));
        keel_rwlock_write_unlock(&rw);
        CHECK(0, atomic_load(&rw.state) == 0);
    }

    /* 4. Stackful carrier task trapping while holding read locks. */
    {
        LOCAL(0, scheduler, 0);
        keel_rwlock_t rw;
        keel_rwlock_init(&rw);
        StackfulReadTrapArg arg = {.rw = &rw, .recovered = false};
        SPAWN_LOCAL(0, scheduler, stackful_read_trap_task, &arg);
        LOCAL_IDLE(0, scheduler, after(5 * second));
        CHECK(0, arg.recovered && atomic_load(&rw.state) == 0 && !atomic_load(&rw.poisoned));
        CHECK(0, keel_rwlock_write_lock(&rw));
        keel_rwlock_write_unlock(&rw);
        keel_local_sched_destroy(scheduler);
    }

    /* 5. Stackless task trapping while holding read locks (immediate and contended). */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        keel_rwlock_t rw;
        keel_rwlock_init(&rw);

        SlReadTrapArg immediate;
        memset(&immediate, 0, sizeof(immediate));
        immediate.rw = &rw;
        immediate.contended = false;
        test_init(&immediate.done, false);
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_read_trap_init, &immediate, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sl_sched, after(5 * second)) == 1);
        CHECK(0, test_load_explicit(&immediate.done, TEST_ACQUIRE) &&
                 atomic_load(&rw.state) == 0 && !atomic_load(&rw.poisoned));
        CHECK(0, keel_rwlock_write_lock(&rw));
        keel_rwlock_write_unlock(&rw);

        SlReadTrapArg contended;
        memset(&contended, 0, sizeof(contended));
        contended.rw = &rw;
        contended.contended = true;
        test_semaphore_init(&contended.armed);
        test_init(&contended.done, false);
        CHECK(0, keel_rwlock_write_lock(&rw));
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_read_trap_init, &contended, NULL) == 0);
        CHECK(0, test_semaphore_wait(&contended.armed, (uint64_t)after(5 * second)));
        sleep_ms(5);
        keel_rwlock_write_unlock(&rw);
        CHECK(0, keel_sl_sched_wait_idle(sl_sched, after(5 * second)) == 1);
        CHECK(0, test_load_explicit(&contended.done, TEST_ACQUIRE) &&
                 atomic_load(&rw.state) == 0 && !atomic_load(&rw.poisoned));
        CHECK(0, keel_rwlock_write_lock(&rw));
        keel_rwlock_write_unlock(&rw);
        test_semaphore_destroy(&contended.armed);
        keel_sl_sched_destroy(sl_sched);
    }
}

typedef struct {
    keel_cold_err_t errors[32];
    TEST_ATOMIC(unsigned) ready;
    TEST_ATOMIC(bool) start;
} ColdRenderScene;

static void render_shared_cold_errors(void* arg) {
    ColdRenderScene* scene = arg;
    test_fetch_add_explicit(&scene->ready, 1, TEST_RELEASE);
    while (!test_load_explicit(&scene->start, TEST_ACQUIRE)) sleep_ms(1);
    for (size_t i = 0; i < ARRAY_COUNT(scene->errors); ++i) {
        keel_cold_err_t error = scene->errors[i];
        CHECK(0, keel_cold_err_pin_packet(error));
        CHECK(0, keel_cold_err_packet_pinned(error));
        const char* json = keel_cold_err_format_json(error);
        const char* chain = keel_cold_err_format_chain(error);
        CHECK(0, strstr(json, "\"code\":\"SHARED\"") && strstr(chain, "[SHARED] concurrent render"));
        CHECK(0, json == keel_cold_err_format_json(error) && chain == keel_cold_err_format_chain(error));
        keel_cold_err_unpin_packet(error);
        keel_cold_err_t own = keel_cold_err_new("OWNED", "thread-local allocation", 0);
        keel_cold_err_free(own);
    }
}

static void test_cold_render_concurrently(void) {
    const int64_t baseline = keel_cold_err_live_count();
    ColdRenderScene scene = {0};
    for (size_t i = 0; i < ARRAY_COUNT(scene.errors); ++i) {
        scene.errors[i] = keel_cold_err_new("SHARED", "concurrent render", 0);
    }
    keel_os_thread_t workers[8];
    for (size_t i = 0; i < ARRAY_COUNT(workers); ++i) workers[i] = start_thread(render_shared_cold_errors, &scene);
    while (test_load_explicit(&scene.ready, TEST_ACQUIRE) < ARRAY_COUNT(workers)) sleep_ms(1);
    test_store_explicit(&scene.start, true, TEST_RELEASE);
    join_threads(workers, ARRAY_COUNT(workers));
    for (size_t i = 0; i < ARRAY_COUNT(scene.errors); ++i) {
        CHECK(0, !keel_cold_err_packet_pinned(scene.errors[i]));
        keel_cold_err_free(scene.errors[i]);
    }
    CHECK(0, keel_cold_err_live_count() == baseline);
}

static void test_cold_allocation_failure(void) {
    const int64_t baseline = keel_cold_err_live_count();
    keel_cold_err_test_fail_alloc(0);
    keel_cold_err_t oom = keel_cold_err_new("LOST", "allocation failure", 1);
    CHECK(0, keel_cold_err_test_alloc_failures() == 1);
    CHECK(0, strcmp(keel_cold_err_code(oom), "OUT_OF_MEMORY") == 0);
    CHECK(0, keel_cold_err_pin_packet(oom));
    keel_cold_err_unpin_packet(oom);
    keel_cold_err_free(oom);
    CHECK(0, strstr(keel_cold_err_format_json(oom), "\"code\":\"OUT_OF_MEMORY\""));

    keel_cold_err_t original = keel_cold_err_new("ORIGINAL", "still live", 1);
    keel_cold_err_test_fail_alloc(0);
    CHECK(0, strstr(keel_cold_err_format_json(original), "OUT_OF_MEMORY"));
    CHECK(0, strstr(keel_cold_err_format_json(original), "ORIGINAL"));
    const keel_cold_err_t children[] = {original, oom, oom};
    keel_cold_err_t aggregate = keel_cold_err_aggregate("GROUP", "mixed causes", 0, children, ARRAY_COUNT(children));
    CHECK(0, keel_cold_err_cause_count(aggregate) == 3 && keel_cold_err_has_code(aggregate, "OUT_OF_MEMORY"));
    keel_cold_err_free(aggregate);

    keel_cold_err_t shared = keel_cold_err_new("SHARED", "aliased causes", 0);
    const keel_cold_err_t aliases[] = {shared, keel_cold_err_context(shared, "VIEW", "same packet", 0)};
    keel_cold_err_test_fail_alloc(1);
    CHECK(0, keel_cold_err_aggregate("GROUP", "allocation failure", 0, aliases, ARRAY_COUNT(aliases)) == oom);
    CHECK(0, keel_cold_err_test_alloc_failures() == 1 && keel_cold_err_live_count() == baseline);
    keel_cold_err_test_fail_alloc(-1);
}


extern int32_t kova_select_arm_stackless(const void* arms, size_t count, void* cancel, int64_t deadline,
                                         size_t* winner_out, void* op, void* ctx,
                                         void** state_out, uint64_t* deadline_out);

typedef struct {
    keel_mpmc_chan_t* chans[8];
    int64_t values[8];
    keel_cancel_state_t* cancel_a;
    keel_cancel_state_t* cancel_b;
    keel_cancel_state_t* overall_cancel;
    int64_t deadline;
    int64_t arm_deadline;
    bool ordered;
    TestSemaphore armed;
    size_t winner;
    int32_t status;
    bool suspended;
} SlSelectLifetimeArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlSelectLifetimeArg* arg;
} SlSelectLifetimeFrame;

static void clobber_stack_region(void) {
    volatile unsigned char trash[2048];
    for (size_t i = 0; i < sizeof(trash); ++i) trash[i] = 0x5Au;
}

static keel_coro_frame_hdr_t* arm_sl_select_from_local(keel_task_ctx_t* ctx, SlSelectLifetimeArg* arg) {
    keel_select_arm_t local_arms[10];
    size_t count = 0;
    if (arg->ordered) {
        const int64_t origin = after(0);
        local_arms[0] = (keel_select_arm_t){.kind = KEEL_SELECT_ABI_ORDERED, .as = {.deadline_ns = origin}};
        local_arms[1] = SELECT_RECV(arg->chans[0], &arg->values[0]);
        local_arms[2] = SELECT_DEADLINE(arg->arm_deadline);
        local_arms[3] = SELECT_CANCEL(NULL);
        count = 4;
    } else {
        for (size_t i = 0; i < 7; ++i) local_arms[i] = SELECT_RECV(arg->chans[i], &arg->values[i]);
        local_arms[7] = SELECT_CANCEL(arg->cancel_a);
        local_arms[8] = SELECT_RECV(arg->chans[7], &arg->values[7]);
        local_arms[9] = SELECT_CANCEL(arg->cancel_b);
        count = 10;
    }
    keel_coro_frame_hdr_t* child = keel_sl_select_wait_init(
        ctx, local_arms, count, arg->overall_cancel, arg->deadline, &arg->winner, &arg->status);
    /* Overwrite the helper's local descriptor storage immediately after arming. */
    memset(local_arms, 0xA5, sizeof(local_arms));
    return child;
}

static int32_t sl_select_lifetime_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlSelectLifetimeFrame* f = (SlSelectLifetimeFrame*)h;
    if (h->state == 0) {
        h->state = 1;
        keel_coro_frame_hdr_t* child = arm_sl_select_from_local(ctx, f->arg);
        clobber_stack_region();
        if (child) {
            f->arg->suspended = true;
            test_semaphore_post(&f->arg->armed);
            return KEEL_POLL_TAILCALL;
        }
        test_semaphore_post(&f->arg->armed);
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_select_lifetime_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_select_lifetime_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlSelectLifetimeFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlSelectLifetimeArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_select_lifetime_resume, sl_select_lifetime_destroy,
                         "sl_select_lifetime", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    SlSelectLifetimeArg* arg;
    keel_mpmc_chan_t* send_chan;
    int64_t send_value;
    keel_cancel_state_t* trigger_token;
} SlSelectTrigger;

static void sl_select_trigger_thread(void* raw) {
    SlSelectTrigger* trigger = (SlSelectTrigger*)raw;
    CHECK(0, test_semaphore_wait(&trigger->arg->armed, (uint64_t)after(5 * second)));
    sleep_ms(5);
    if (trigger->trigger_token) {
        keel_cancel_trigger(trigger->trigger_token);
    } else if (trigger->send_chan) {
        TRY_SEND(0, trigger->send_chan, trigger->send_value);
    }
}

/* Slab exhaustion is fatal, so CTest runs this probe in its own process. */
static void test_stackless_select_frame_budget(void) {
    CHANNEL(0, ch, 1);
    CANCEL_TOKEN(tok, 0);
    int64_t value = -1;
    const keel_select_arm_t arms[] = {SELECT_RECV(ch, &value), SELECT_CANCEL(&tok)};
    keel_task_ctx_t* ctx = keel_task_ctx_create(64u);
    CHECK(0, ctx != NULL);
    WAIT_OP(0, op);
    size_t winner = 123;
    void* state = NULL;
    uint64_t deadline = 0;
    (void)kova_select_arm_stackless(arms, 2, NULL, 0, &winner, &op, ctx, &state, &deadline);
    CHECK(0, false);
}

static void test_stackless_select_cancel_descriptor_lifetime(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
    CHECK(0, sched != NULL);

    /* 1. >8 arms mixing multiple CANCEL_ARM and RECV_ARM; local arms clobbered after PENDING;
     *    woken by another thread sending on arm 8 (verifies copied CANCEL_ARM scan on claim_ready
     *    and preserves original RECV_ARM output slot semantics). */
    {
        SlSelectLifetimeArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.armed);
        for (size_t i = 0; i < 8; ++i) {
            arg.chans[i] = keel_mpmc_chan_create(1);
            CHECK(0, arg.chans[i] != NULL);
            arg.values[i] = -1;
        }
        CANCEL_TOKEN(cancel_a, 0);
        CANCEL_TOKEN(cancel_b, 0);
        arg.cancel_a = &cancel_a;
        arg.cancel_b = &cancel_b;
        arg.winner = 999;
        arg.status = -1;

        SlSelectTrigger trigger = {.arg = &arg, .send_chan = arg.chans[7], .send_value = 4242, .trigger_token = NULL};
        keel_os_thread_t producer = start_thread(sl_select_trigger_thread, &trigger);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_select_lifetime_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        keel_os_thread_join(producer);

        CHECK(0, arg.suspended && arg.status == KEEL_WAIT_OK && arg.winner == 8 && arg.values[7] == 4242);
        for (size_t i = 0; i < 7; ++i) CHECK(0, arg.values[i] == -1);
        /* Trigger both tokens after completion to confirm all cancel subscriptions were unsubscribed. */
        keel_cancel_trigger(&cancel_a);
        keel_cancel_trigger(&cancel_b);
        for (size_t i = 0; i < 8; ++i) keel_mpmc_chan_destroy(arg.chans[i]);
        test_semaphore_destroy(&arg.armed);
    }

    /* 2. >8 arms mixing multiple CANCEL_ARM and RECV_ARM; local arms clobbered after PENDING;
     *    woken by another thread triggering the second CANCEL_ARM at original index 9. */
    {
        SlSelectLifetimeArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.armed);
        for (size_t i = 0; i < 8; ++i) {
            arg.chans[i] = keel_mpmc_chan_create(1);
            CHECK(0, arg.chans[i] != NULL);
            arg.values[i] = -1;
        }
        CANCEL_TOKEN(cancel_a, 0);
        CANCEL_TOKEN(cancel_b, 0);
        arg.cancel_a = &cancel_a;
        arg.cancel_b = &cancel_b;
        arg.winner = 999;
        arg.status = -1;

        SlSelectTrigger trigger = {.arg = &arg, .send_chan = NULL, .send_value = 0, .trigger_token = &cancel_b};
        keel_os_thread_t canceller = start_thread(sl_select_trigger_thread, &trigger);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_select_lifetime_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        keel_os_thread_join(canceller);

        CHECK(0, arg.suspended && arg.status == KEEL_SYNC_WAIT_CANCELED && arg.winner == 9);
        for (size_t i = 0; i < 8; ++i) CHECK(0, arg.values[i] == -1);
        keel_cancel_trigger(&cancel_a);
        for (size_t i = 0; i < 8; ++i) keel_mpmc_chan_destroy(arg.chans[i]);
        test_semaphore_destroy(&arg.armed);
    }

    /* 3. Ordered stackless select with cancel arm and explicit deadline preservation. */
    {
        SlSelectLifetimeArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.armed);
        arg.chans[0] = keel_mpmc_chan_create(1);
        CHECK(0, arg.chans[0] != NULL);
        arg.values[0] = -1;
        CANCEL_TOKEN(overall, 0);
        arg.overall_cancel = &overall;
        arg.ordered = true;
        arg.arm_deadline = after(5 * second);
        arg.deadline = 0;
        arg.winner = 999;
        arg.status = -1;

        SlSelectTrigger trigger = {.arg = &arg, .send_chan = NULL, .send_value = 0, .trigger_token = &overall};
        keel_os_thread_t canceller = start_thread(sl_select_trigger_thread, &trigger);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_select_lifetime_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        keel_os_thread_join(canceller);

        CHECK(0, arg.suspended && arg.status == KEEL_SYNC_WAIT_CANCELED && arg.winner == 2 && arg.values[0] == -1);
        keel_mpmc_chan_destroy(arg.chans[0]);
        test_semaphore_destroy(&arg.armed);
    }

    {
        SlSelectLifetimeArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.armed);
        arg.chans[0] = keel_mpmc_chan_create(1);
        CHECK(0, arg.chans[0] != NULL);
        arg.values[0] = -1;
        arg.ordered = true;
        arg.arm_deadline = after(5 * second);
        arg.deadline = after(15 * INT64_C(1000000));
        arg.winner = 999;
        arg.status = -1;

        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_select_lifetime_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        CHECK(0, arg.suspended && arg.status == KEEL_SYNC_WAIT_TIMED_OUT &&
              arg.winner == KEEL_SELECT_NO_ARM && arg.values[0] == -1);
        keel_mpmc_chan_destroy(arg.chans[0]);
        test_semaphore_destroy(&arg.armed);
    }

    /* 4. Overflow check and arm failure releasing allocated frame. */
    {
        CHANNEL(0, ch, 1);
        CANCEL_TOKEN(tok, 0);
        int64_t val = -1;
        const keel_select_arm_t arms[] = {SELECT_RECV(ch, &val), SELECT_CANCEL(&tok)};

        /* 4a. Count overflow fails before allocation and before arming wait_op. */
        keel_task_ctx_t* overflow_ctx = keel_task_ctx_create(64u * 1024u);
        CHECK(0, overflow_ctx != NULL);
        WAIT_OP(0, overflow_op);
        overflow_op.winning_arm = 777;
        size_t winner = 123;
        void* state = (void*)(uintptr_t)0x1;
        uint64_t dl_out = 0;
        CHECK(0, kova_select_arm_stackless(arms, ((size_t)-1) / 2u, NULL, 0, &winner,
                                           &overflow_op, overflow_ctx, &state, &dl_out) == KEEL_SYNC_WAIT_CLOSED);
        CHECK(0, state == NULL && overflow_op.winning_arm == 777);
        keel_wait_op_destroy(&overflow_op);
        keel_task_ctx_free(overflow_ctx);

        /* 4b. Arm failure (unattached ctx has NULL waker) frees the allocated frame with exact size/flags/ctx. */
        keel_task_ctx_t* unattached_ctx = keel_task_ctx_create(64u * 1024u);
        CHECK(0, unattached_ctx != NULL);
        uint32_t probe_flags_before = 0;
        void* mark_before = keel_task_frame_alloc(unattached_ctx, 16u, &probe_flags_before);
        CHECK(0, mark_before != NULL);
        keel_task_frame_free(unattached_ctx, mark_before, 16u, probe_flags_before);
        int32_t out_status = 0;
        winner = 123;
        CHECK(0, keel_sl_select_wait_init(unattached_ctx, arms, 2, NULL, 0, &winner, &out_status) == NULL);
        CHECK(0, out_status == KEEL_SYNC_WAIT_CLOSED && winner == KEEL_SELECT_NO_ARM);
        uint32_t probe_flags_after = 0;
        void* mark_after = keel_task_frame_alloc(unattached_ctx, 16u, &probe_flags_after);
        CHECK(0, mark_after == mark_before);
        keel_task_frame_free(unattached_ctx, mark_after, 16u, probe_flags_after);
        keel_task_ctx_free(unattached_ctx);

        keel_mpmc_chan_destroy(ch);
    }

    keel_sl_sched_destroy(sched);
}


typedef struct {
    int64_t handle;
    bool is_supervisor;
    bool cancel_parent_before_wait;
    int child_return_code;
    TestSemaphore child_started;
    TestSemaphore release_child;
    TestSemaphore parent_armed;
    TEST_ATOMIC(keel_task_ctx_t*) parent_ctx;
    TEST_ATOMIC(bool) child_exited;
    TEST_ATOMIC(bool) parent_done;
    int32_t result;
} SlDrainTestArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlDrainTestArg* arg;
} SlDrainParentFrame;

SCOPED_TASK(sl_delayed_drain_child) {
    UNUSED_SCOPE_METADATA;
    SlDrainTestArg* test = (SlDrainTestArg*)arg;
    test_semaphore_post(&test->child_started);
    CHECK(0, test_semaphore_wait(&test->release_child, (uint64_t)after(5 * second)));
    test_store_explicit(&test->child_exited, true, TEST_RELEASE);
    return test->child_return_code;
}

static void sl_release_on_cancel(void* arg) {
    test_semaphore_post(arg);
}

SCOPED_TASK(sl_cancel_drain_child) {
    SlDrainTestArg* test = arg;
    keel_cancel_subscription_t* sub = keel_cancel_subscribe(cancel, sl_release_on_cancel, &test->release_child);
    CHECK(0, sub);
    int result = sl_delayed_drain_child(cancel, arg, out);
    keel_cancel_unsubscribe(sub);
    return result;
}

static int32_t sl_drain_parent_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlDrainParentFrame* f = (SlDrainParentFrame*)h;
    SlDrainTestArg* test = f->arg;
    if (h->state == 0) {
        h->state = 1;
        if (test->cancel_parent_before_wait) {
            keel_task_cancel_current();
            CHECK(0, keel_task_is_canceled());
        }
        test_store_explicit(&test->parent_ctx, ctx, TEST_RELEASE);
        keel_coro_frame_hdr_t* child = test->is_supervisor
            ? keel_sl_vsupervisor_drain_init(ctx, test->handle, &test->result)
            : keel_sl_vscope_join_init(ctx, test->handle, &test->result);
        test_semaphore_post(&test->parent_armed);
        if (child) return KEEL_POLL_TAILCALL;
    }
    CHECK(0, test_load_explicit(&test->child_exited, TEST_ACQUIRE));
    test_store_explicit(&test->parent_done, true, TEST_RELEASE);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_drain_parent_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_drain_parent_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlDrainParentFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlDrainTestArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_drain_parent_resume, sl_drain_parent_destroy,
                         "sl_drain_parent", sizeof(*f), flags);
    return &f->hdr;
}

static void sl_drain_arg_init(SlDrainTestArg* arg, int64_t handle, bool is_supervisor,
                              bool cancel_parent_before_wait, int child_return_code) {
    memset(arg, 0, sizeof(*arg));
    arg->handle = handle;
    arg->is_supervisor = is_supervisor;
    arg->cancel_parent_before_wait = cancel_parent_before_wait;
    arg->child_return_code = child_return_code;
    arg->result = -99;
    test_init(&arg->parent_ctx, NULL);
    test_init(&arg->child_exited, false);
    test_init(&arg->parent_done, false);
    test_semaphore_init(&arg->child_started);
    test_semaphore_init(&arg->release_child);
    test_semaphore_init(&arg->parent_armed);
}

static void sl_drain_arg_destroy(SlDrainTestArg* arg) {
    test_semaphore_destroy(&arg->parent_armed);
    test_semaphore_destroy(&arg->release_child);
    test_semaphore_destroy(&arg->child_started);
}

static void sl_drain_repoll_while_blocked(SlDrainTestArg* arg, int repolls) {
    CHECK(0, test_semaphore_wait(&arg->parent_armed, (uint64_t)after(5 * second)));
    sleep_ms(10);
    CHECK(0, !test_load_explicit(&arg->child_exited, TEST_ACQUIRE));
    CHECK(0, !test_load_explicit(&arg->parent_done, TEST_ACQUIRE));
    keel_task_ctx_t* parent_ctx = test_load_explicit(&arg->parent_ctx, TEST_ACQUIRE);
    CHECK(0, parent_ctx != NULL);
    for (int i = 0; i < repolls; ++i) {
        extern void* kova_sl_ctx_sched_task(keel_task_ctx_t* ctx);
        extern uint32_t kova_sl_task_wait_gen(void* view);
        extern int32_t kova_sl_wait_wake_gen(void* task, int32_t status, uint32_t expected_gen);
        void* view = kova_sl_ctx_sched_task(parent_ctx);
        (void)kova_sl_wait_wake_gen(view, 0, kova_sl_task_wait_gen(view));
        sleep_ms(5);
        CHECK(0, !test_load_explicit(&arg->child_exited, TEST_ACQUIRE));
        CHECK(0, !test_load_explicit(&arg->parent_done, TEST_ACQUIRE));
    }
}

typedef struct {
    keel_completion_t completion;
    int32_t status;
    TEST_ATOMIC(bool) done;
} SlInterruptibleCancelArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlInterruptibleCancelArg* arg;
} SlInterruptibleCancelFrame;

static int32_t sl_interruptible_cancel_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlInterruptibleCancelFrame* f = (SlInterruptibleCancelFrame*)h;
    if (h->state == 0) {
        h->state = 1;
        keel_task_cancel_current();
        if (keel_sl_completion_wait_init(ctx, &f->arg->completion, NULL, 0, &f->arg->status))
            return KEEL_POLL_TAILCALL;
    }
    test_store_explicit(&f->arg->done, true, TEST_RELEASE);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_interruptible_cancel_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_interruptible_cancel_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlInterruptibleCancelFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlInterruptibleCancelArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_interruptible_cancel_resume, sl_interruptible_cancel_destroy,
                         "sl_interruptible_cancel", sizeof(*f), flags);
    return &f->hdr;
}

static void test_stackless_uninterruptible_drains(void) {
    WS(0, ws, 2);

    /* 1. TaskScope: parent already canceled, delayed child exit, extra repolls, normal completion (-1). */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        keel_vscope_t* scope = keel_vscope_create_ws(ws, NULL, 0);
        CHECK(0, scope != NULL);
        SlDrainTestArg arg;
        sl_drain_arg_init(&arg, (int64_t)(uintptr_t)scope, false, true, 0);
        CHECK(0, keel_vscope_spawn(scope, sl_delayed_drain_child, &arg) == KEEL_SPAWN_OK);
        CHECK(0, test_semaphore_wait(&arg.child_started, (uint64_t)after(5 * second)));
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_drain_parent_init, &arg, NULL) == 0);
        sl_drain_repoll_while_blocked(&arg, 3);
        test_semaphore_post(&arg.release_child);
        CHECK(0, keel_sl_sched_wait_idle(sl_sched, after(5 * second)) == 1);
        WS_IDLE(0, ws, after(5 * second));
        CHECK(0, test_load_explicit(&arg.child_exited, TEST_ACQUIRE));
        CHECK(0, test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        CHECK(0, arg.result == -1);
        sl_drain_arg_destroy(&arg);
        keel_vscope_destroy(scope);
        keel_sl_sched_destroy(sl_sched);
    }

    /* 2. TaskScope: child error status takes priority over parent cancellation after uninterruptible drain. */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        keel_vscope_t* scope = keel_vscope_create_ws(ws, NULL, 0);
        CHECK(0, scope != NULL);
        SlDrainTestArg arg;
        sl_drain_arg_init(&arg, (int64_t)(uintptr_t)scope, false, true, 7);
        CHECK(0, keel_vscope_spawn(scope, sl_delayed_drain_child, &arg) == KEEL_SPAWN_OK);
        CHECK(0, test_semaphore_wait(&arg.child_started, (uint64_t)after(5 * second)));
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_drain_parent_init, &arg, NULL) == 0);
        sl_drain_repoll_while_blocked(&arg, 3);
        test_semaphore_post(&arg.release_child);
        CHECK(0, keel_sl_sched_wait_idle(sl_sched, after(5 * second)) == 1);
        WS_IDLE(0, ws, after(5 * second));
        CHECK(0, test_load_explicit(&arg.child_exited, TEST_ACQUIRE));
        CHECK(0, test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        CHECK(0, arg.result == 7);
        sl_drain_arg_destroy(&arg);
        keel_vscope_destroy(scope);
        keel_sl_sched_destroy(sl_sched);
    }

    /* 3. TaskScope: pre-drain cancel is NOT overwritten by deadline expiring during drain (-1, not -2). */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        keel_vscope_t* scope = keel_vscope_create_ws(ws, NULL, after(30 * INT64_C(1000000)));
        CHECK(0, scope != NULL);
        SlDrainTestArg arg;
        sl_drain_arg_init(&arg, (int64_t)(uintptr_t)scope, false, true, 0);
        CHECK(0, keel_vscope_spawn(scope, sl_delayed_drain_child, &arg) == KEEL_SPAWN_OK);
        CHECK(0, test_semaphore_wait(&arg.child_started, (uint64_t)after(5 * second)));
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_drain_parent_init, &arg, NULL) == 0);
        sl_drain_repoll_while_blocked(&arg, 2);
        sleep_ms(35);
        {
            extern void* kova_sl_ctx_sched_task(keel_task_ctx_t* ctx);
            extern uint32_t kova_sl_task_wait_gen(void* view);
            extern int32_t kova_sl_wait_wake_gen(void* task, int32_t status, uint32_t expected_gen);
            keel_task_ctx_t* parent_ctx = test_load_explicit(&arg.parent_ctx, TEST_ACQUIRE);
            void* view = kova_sl_ctx_sched_task(parent_ctx);
            (void)kova_sl_wait_wake_gen(view, 0, kova_sl_task_wait_gen(view));
        }
        sleep_ms(5);
        CHECK(0, !test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        test_semaphore_post(&arg.release_child);
        CHECK(0, keel_sl_sched_wait_idle(sl_sched, after(5 * second)) == 1);
        WS_IDLE(0, ws, after(5 * second));
        CHECK(0, test_load_explicit(&arg.child_exited, TEST_ACQUIRE));
        CHECK(0, test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        CHECK(0, arg.result == -1);
        sl_drain_arg_destroy(&arg);
        keel_vscope_destroy(scope);
        keel_sl_sched_destroy(sl_sched);
    }

    /* 4. TaskScope: pre-drain timeout is preserved across uninterruptible drain (-2). */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        keel_vscope_t* scope = keel_vscope_create_ws(ws, NULL, after(15 * INT64_C(1000000)));
        CHECK(0, scope != NULL);
        SlDrainTestArg arg;
        sl_drain_arg_init(&arg, (int64_t)(uintptr_t)scope, false, false, 0);
        CHECK(0, keel_vscope_spawn(scope, sl_delayed_drain_child, &arg) == KEEL_SPAWN_OK);
        CHECK(0, test_semaphore_wait(&arg.child_started, (uint64_t)after(5 * second)));
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_drain_parent_init, &arg, NULL) == 0);
        sl_drain_repoll_while_blocked(&arg, 2);
        sleep_ms(25);
        {
            extern void* kova_sl_ctx_sched_task(keel_task_ctx_t* ctx);
            extern uint32_t kova_sl_task_wait_gen(void* view);
            extern int32_t kova_sl_wait_wake_gen(void* task, int32_t status, uint32_t expected_gen);
            keel_task_ctx_t* parent_ctx = test_load_explicit(&arg.parent_ctx, TEST_ACQUIRE);
            void* view = kova_sl_ctx_sched_task(parent_ctx);
            (void)kova_sl_wait_wake_gen(view, 0, kova_sl_task_wait_gen(view));
        }
        sleep_ms(5);
        CHECK(0, !test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        test_semaphore_post(&arg.release_child);
        CHECK(0, keel_sl_sched_wait_idle(sl_sched, after(5 * second)) == 1);
        WS_IDLE(0, ws, after(5 * second));
        CHECK(0, test_load_explicit(&arg.child_exited, TEST_ACQUIRE));
        CHECK(0, test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        CHECK(0, arg.result == -2);
        sl_drain_arg_destroy(&arg);
        keel_vscope_destroy(scope);
        keel_sl_sched_destroy(sl_sched);
    }

    /* 5. TaskScope: forced destruction cancels and drains the child before freeing the parent. */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        keel_vscope_t* scope = keel_vscope_create_ws(ws, NULL, 0);
        CHECK(0, scope != NULL);
        SlDrainTestArg arg;
        sl_drain_arg_init(&arg, (int64_t)(uintptr_t)scope, false, false, 0);
        CHECK(0, keel_vscope_spawn(scope, sl_cancel_drain_child, &arg) == KEEL_SPAWN_OK);
        CHECK(0, test_semaphore_wait(&arg.child_started, (uint64_t)after(5 * second)));
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_drain_parent_init, &arg, NULL) == 0);
        sl_drain_repoll_while_blocked(&arg, 2);
        keel_sl_sched_destroy(sl_sched);
        CHECK(0, !test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        CHECK(0, test_load_explicit(&arg.child_exited, TEST_ACQUIRE));
        WS_IDLE(0, ws, after(5 * second));
        sl_drain_arg_destroy(&arg);
        keel_vscope_destroy(scope);
    }

    /* 6. Supervisor: parent already canceled, delayed child exit, extra repolls, normal completion. */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        keel_vsupervisor_t* supervisor = keel_vsupervisor_create_ws(ws, 0);
        CHECK(0, supervisor != NULL);
        SlDrainTestArg arg;
        sl_drain_arg_init(&arg, (int64_t)(uintptr_t)supervisor, true, true, 0);
        CHECK(0, keel_vsupervisor_adopt(supervisor, sl_delayed_drain_child, &arg) == KEEL_SPAWN_OK);
        CHECK(0, test_semaphore_wait(&arg.child_started, (uint64_t)after(5 * second)));
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_drain_parent_init, &arg, NULL) == 0);
        sl_drain_repoll_while_blocked(&arg, 3);
        test_semaphore_post(&arg.release_child);
        CHECK(0, keel_sl_sched_wait_idle(sl_sched, after(5 * second)) == 1);
        WS_IDLE(0, ws, after(5 * second));
        CHECK(0, test_load_explicit(&arg.child_exited, TEST_ACQUIRE));
        CHECK(0, test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        sl_drain_arg_destroy(&arg);
        keel_vsupervisor_destroy(supervisor);
        keel_sl_sched_destroy(sl_sched);
    }

    /* 7. Supervisor: forced destruction unregisters waiter before freeing frame; child exits after destroy. */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        keel_vsupervisor_t* supervisor = keel_vsupervisor_create_ws(ws, 0);
        CHECK(0, supervisor != NULL);
        SlDrainTestArg arg;
        sl_drain_arg_init(&arg, (int64_t)(uintptr_t)supervisor, true, true, 0);
        CHECK(0, keel_vsupervisor_adopt(supervisor, sl_delayed_drain_child, &arg) == KEEL_SPAWN_OK);
        CHECK(0, test_semaphore_wait(&arg.child_started, (uint64_t)after(5 * second)));
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_drain_parent_init, &arg, NULL) == 0);
        sl_drain_repoll_while_blocked(&arg, 2);
        keel_sl_sched_destroy(sl_sched);
        CHECK(0, !test_load_explicit(&arg.parent_done, TEST_ACQUIRE));
        CHECK(0, !test_load_explicit(&arg.child_exited, TEST_ACQUIRE));
        test_semaphore_post(&arg.release_child);
        WS_IDLE(0, ws, after(5 * second));
        CHECK(0, test_load_explicit(&arg.child_exited, TEST_ACQUIRE));
        sl_drain_arg_destroy(&arg);
        keel_vsupervisor_destroy(supervisor);
    }

    /* 8. Ordinary interruptible stackless wait still responds to task cancellation. */
    {
        keel_sl_sched_t* sl_sched = keel_sl_sched_create(2, 0);
        CHECK(0, sl_sched != NULL);
        SlInterruptibleCancelArg arg;
        memset(&arg, 0, sizeof(arg));
        keel_completion_init(&arg.completion);
        arg.status = -1;
        test_init(&arg.done, false);
        CHECK(0, keel_sl_sched_spawn_frame(sl_sched, sl_interruptible_cancel_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sl_sched, after(5 * second)) == 1);
        CHECK(0, test_load_explicit(&arg.done, TEST_ACQUIRE) && arg.status == KEEL_SYNC_WAIT_CANCELED);
        keel_sl_sched_destroy(sl_sched);
    }

    keel_ws_sched_destroy(ws);
}

typedef struct {
    uint32_t park_kind;
    uint64_t deadline_ns;
    TestSemaphore child_parking;
    TEST_ATOMIC(bool) child_exited;
    TEST_ATOMIC(bool) saw_canceled;
    TEST_ATOMIC(bool) io_ready;
    int64_t last_status;
} SlLinkedParkCancelArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlLinkedParkCancelArg* arg;
} SlLinkedParkCancelFrame;

static int32_t sl_linked_park_child_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlLinkedParkCancelFrame* f = (SlLinkedParkCancelFrame*)h;
    if (h->state == 0) {
        h->state = 1;
        test_semaphore_post(&f->arg->child_parking);
        return keel_sl_park_commit(ctx, f->arg->park_kind, f->arg->deadline_ns, NULL, NULL);
    }
    if (!keel_task_is_canceled()) {
        return keel_sl_park_commit(ctx, f->arg->park_kind, f->arg->deadline_ns, NULL, NULL);
    }
    f->arg->last_status = keel_sl_last_status();
    test_store_explicit(&f->arg->saw_canceled, true, TEST_RELEASE);
    test_store_explicit(&f->arg->child_exited, true, TEST_RELEASE);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_linked_park_child_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_linked_park_child_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlLinkedParkCancelFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlLinkedParkCancelArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_linked_park_child_resume, sl_linked_park_child_destroy,
                         "sl_linked_park_child", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    int64_t scope;
    int32_t result;
    TestSemaphore join_armed;
    TEST_ATOMIC(bool) parent_done;
} SlLinkedJoinParentArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlLinkedJoinParentArg* arg;
} SlLinkedJoinParentFrame;

static int32_t sl_linked_join_parent_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlLinkedJoinParentFrame* f = (SlLinkedJoinParentFrame*)h;
    if (h->state == 0) {
        h->state = 1;
        test_semaphore_post(&f->arg->join_armed);
        if (keel_sl_vscope_join_init(ctx, f->arg->scope, &f->arg->result))
            return KEEL_POLL_TAILCALL;
    }
    test_store_explicit(&f->arg->parent_done, true, TEST_RELEASE);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_linked_join_parent_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_linked_join_parent_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlLinkedJoinParentFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlLinkedJoinParentArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_linked_join_parent_resume, sl_linked_join_parent_destroy,
                         "sl_linked_join_parent", sizeof(*f), flags);
    return &f->hdr;
}

static void test_stackless_scope_cancel_linked_park(void) {
    const struct {
        uint32_t park_kind;
        bool with_long_deadline;
    } cases[] = {
        {KEEL_SL_PARK_REACTOR, false},
        {KEEL_SL_PARK_OFFLOAD, false},
        {KEEL_SL_PARK_REACTOR, true},
    };
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i) {
        const keel_sl_stats_t before = keel_sl_global_stats();
        int64_t mgr = keel_vthread_isolated_create(2, 64);
        CHECK(0, mgr != 0);
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        CHECK(0, scope != 0);
        keel_sl_sched_t* parent_sched = keel_sl_sched_create(2, 0);
        CHECK(0, parent_sched != NULL);

        SlLinkedParkCancelArg child_arg;
        memset(&child_arg, 0, sizeof(child_arg));
        child_arg.park_kind = cases[i].park_kind;
        child_arg.deadline_ns = cases[i].with_long_deadline ? (uint64_t)after(10 * second) : 0;
        child_arg.last_status = -99;
        test_semaphore_init(&child_arg.child_parking);
        test_init(&child_arg.child_exited, false);
        test_init(&child_arg.saw_canceled, false);
        test_init(&child_arg.io_ready, false);

        SlLinkedJoinParentArg parent_arg;
        memset(&parent_arg, 0, sizeof(parent_arg));
        parent_arg.scope = scope;
        parent_arg.result = -99;
        test_semaphore_init(&parent_arg.join_armed);
        test_init(&parent_arg.parent_done, false);

        CHECK(0, keel_vscope_spawn_stackless(scope, sl_linked_park_child_init, &child_arg, NULL) == KEEL_SPAWN_OK);
        CHECK(0, keel_sl_sched_spawn_frame(parent_sched, sl_linked_join_parent_init, &parent_arg, NULL) == 0);

        CHECK(0, test_semaphore_wait(&child_arg.child_parking, (uint64_t)after(5 * second)));
        CHECK(0, test_semaphore_wait(&parent_arg.join_armed, (uint64_t)after(5 * second)));
        /* Let the child transition to PARKED + T_WAIT_LINKED before cancelling the scope. */
        sleep_ms(20);
        CHECK(0, !test_load_explicit(&child_arg.child_exited, TEST_ACQUIRE));
        CHECK(0, !test_load_explicit(&parent_arg.parent_done, TEST_ACQUIRE));

        keel_vthread_scope_cancel(scope);
        CHECK(0, keel_sl_sched_wait_idle(parent_sched, after(2 * second)) == 1);
        CHECK(0, test_load_explicit(&parent_arg.parent_done, TEST_ACQUIRE));
        CHECK(0, test_load_explicit(&child_arg.child_exited, TEST_ACQUIRE));
        CHECK(0, test_load_explicit(&child_arg.saw_canceled, TEST_ACQUIRE));
        CHECK(0, !test_load_explicit(&child_arg.io_ready, TEST_ACQUIRE));
        CHECK(0, parent_arg.result == -1);
        CHECK(0, child_arg.last_status == 1);

        keel_sl_sched_destroy(parent_sched);
        keel_vthread_scope_destroy(scope);
        CHECK(0, keel_vthread_destroy_checked(mgr) == 0);
        test_semaphore_destroy(&parent_arg.join_armed);
        test_semaphore_destroy(&child_arg.child_parking);

        const keel_sl_stats_t after_stats = keel_sl_global_stats();
        CHECK(0, after_stats.active == before.active);
        CHECK(0, after_stats.frame_bytes_live == before.frame_bytes_live);
    }
}


extern void keel_task_ctx_notify_canceled(keel_task_ctx_t* ctx);
extern size_t kova_sl_wait_state_size(void);

typedef struct {
    keel_mpmc_chan_t* chan;
    int64_t value;
    keel_cancel_state_t* overall_cancel;
    bool ordered;
    bool pre_cancel;
    bool wait_for_canceller;
    TestSemaphore armed;
    TEST_ATOMIC(int) canceller_done;
    keel_task_ctx_t* observed_ctx;
    size_t winner;
    int32_t status;
    bool suspended;
} SlTaskCancelSelectArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlTaskCancelSelectArg* arg;
} SlTaskCancelSelectFrame;

static int32_t sl_task_cancel_select_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlTaskCancelSelectFrame* f = (SlTaskCancelSelectFrame*)h;
    if (h->state == 0) {
        h->state = 1;
        f->arg->observed_ctx = ctx;
        if (f->arg->pre_cancel) {
            keel_task_cancel_current();
        }
        keel_select_arm_t arms[4];
        size_t count = 0;
        if (f->arg->ordered) {
            const int64_t origin = after(0);
            arms[0] = (keel_select_arm_t){.kind = KEEL_SELECT_ABI_ORDERED, .as = {.deadline_ns = origin}};
            arms[1] = SELECT_RECV(f->arg->chan, &f->arg->value);
            arms[2] = SELECT_CANCEL(NULL);
            count = 3;
        } else {
            arms[0] = SELECT_RECV(f->arg->chan, &f->arg->value);
            count = 1;
        }
        keel_coro_frame_hdr_t* child = keel_sl_select_wait_init(
            ctx, arms, count, f->arg->overall_cancel, 0, &f->arg->winner, &f->arg->status);
        if (child) {
            f->arg->suspended = true;
            test_semaphore_post(&f->arg->armed);
            return KEEL_POLL_TAILCALL;
        }
        test_semaphore_post(&f->arg->armed);
    }
    if (f->arg->wait_for_canceller && !test_load(&f->arg->canceller_done)) {
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER,
                                   keel_monotonic_now_ns() + 1000000ULL, NULL, NULL);
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_task_cancel_select_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_task_cancel_select_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlTaskCancelSelectFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlTaskCancelSelectArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_task_cancel_select_resume, sl_task_cancel_select_destroy,
                         "sl_task_cancel_select", sizeof(*f), flags);
    return &f->hdr;
}

static void sl_task_cancel_trigger_thread(void* raw) {
    SlTaskCancelSelectArg* arg = (SlTaskCancelSelectArg*)raw;
    CHECK(0, test_semaphore_wait(&arg->armed, (uint64_t)after(5 * second)));
    sleep_ms(10);
    CHECK(0, arg->observed_ctx != NULL);
    keel_task_ctx_notify_canceled(arg->observed_ctx);
    test_store(&arg->canceller_done, 1);
}

static void test_stackless_select_task_cancel_propagation(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
    CHECK(0, sched != NULL);

    /* 1a. Pre-canceled unordered stackless select returns CANCELED immediately without suspending. */
    {
        SlTaskCancelSelectArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.armed);
        arg.chan = keel_mpmc_chan_create(1);
        CHECK(0, arg.chan != NULL);
        arg.value = -1;
        arg.pre_cancel = true;
        arg.winner = 999;
        arg.status = -1;

        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_task_cancel_select_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        CHECK(0, !arg.suspended && arg.status == KEEL_SYNC_WAIT_CANCELED &&
              arg.winner == KEEL_SELECT_NO_ARM && arg.value == -1);
        keel_mpmc_chan_destroy(arg.chan);
        test_semaphore_destroy(&arg.armed);
    }

    /* 1b. Pre-canceled ordered stackless select with cancel arm returns CANCELED immediately. */
    {
        SlTaskCancelSelectArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.armed);
        arg.chan = keel_mpmc_chan_create(1);
        CHECK(0, arg.chan != NULL);
        arg.value = -1;
        arg.ordered = true;
        arg.pre_cancel = true;
        arg.winner = 999;
        arg.status = -1;

        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_task_cancel_select_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        CHECK(0, !arg.suspended && arg.status == KEEL_SYNC_WAIT_CANCELED &&
              arg.winner == 1 && arg.value == -1);
        keel_mpmc_chan_destroy(arg.chan);
        test_semaphore_destroy(&arg.armed);
    }

    /* 2a. Concurrent task cancel wakes parked stackless select with no explicit cancel token. */
    {
        SlTaskCancelSelectArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.armed);
        arg.chan = keel_mpmc_chan_create(1);
        CHECK(0, arg.chan != NULL);
        arg.value = -1;
        arg.winner = 999;
        arg.status = -1;
        arg.wait_for_canceller = true;
        test_init(&arg.canceller_done, 0);

        keel_os_thread_t canceller = start_thread(sl_task_cancel_trigger_thread, &arg);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_task_cancel_select_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        keel_os_thread_join(canceller);

        CHECK(0, arg.suspended && arg.status == KEEL_SYNC_WAIT_CANCELED &&
              arg.winner == KEEL_SELECT_NO_ARM && arg.value == -1);
        keel_mpmc_chan_destroy(arg.chan);
        test_semaphore_destroy(&arg.armed);
    }

    /* 2b. Concurrent task cancel wakes parked stackless select even under an uncanceled overall token. */
    {
        SlTaskCancelSelectArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.armed);
        arg.chan = keel_mpmc_chan_create(1);
        CHECK(0, arg.chan != NULL);
        arg.value = -1;
        CANCEL_TOKEN(parent_tok, 0);
        arg.overall_cancel = &parent_tok;
        arg.winner = 999;
        arg.status = -1;
        arg.wait_for_canceller = true;
        test_init(&arg.canceller_done, 0);

        keel_os_thread_t canceller = start_thread(sl_task_cancel_trigger_thread, &arg);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_task_cancel_select_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        keel_os_thread_join(canceller);

        CHECK(0, arg.suspended && arg.status == KEEL_SYNC_WAIT_CANCELED &&
              arg.winner == KEEL_SELECT_NO_ARM && arg.value == -1);
        /* Trigger parent token after select unwind to verify clean unsubscription. */
        keel_cancel_trigger(&parent_tok);
        keel_mpmc_chan_destroy(arg.chan);
        test_semaphore_destroy(&arg.armed);
    }

    keel_sl_sched_destroy(sched);
}

typedef struct {
    int mode; /* 0: cancel_current then parent; 1: parent then cancel_current; 2: pre-canceled subscribe */
    int64_t scope;
    TEST_ATOMIC(int) hits;
    bool io_canceled_before;
    bool io_canceled_after_self;
    bool parent_canceled_after_self;
    bool io_canceled_after_parent;
    bool sub_was_null;
    TestSemaphore done;
} SlIoCancelParentArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlIoCancelParentArg* arg;
} SlIoCancelParentFrame;

static int32_t sl_io_cancel_parent_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    SlIoCancelParentFrame* f = (SlIoCancelParentFrame*)h;
    SlIoCancelParentArg* arg = f->arg;
    keel_cancel_state_t* parent_io = keel_task_io_cancel();
    CHECK(0, parent_io != NULL);
    arg->io_canceled_before = keel_cancel_is_canceled(parent_io);

    if (arg->mode == 0) {
        keel_cancel_subscription_t* sub = keel_cancel_subscribe(parent_io, count_cancel, &arg->hits);
        CHECK(0, sub != NULL);
        CHECK(0, test_load(&arg->hits) == 0);
        keel_task_cancel_current();
        arg->io_canceled_after_self = keel_cancel_is_canceled(keel_task_io_cancel());
        arg->parent_canceled_after_self = keel_cancel_is_canceled(parent_io);
        CHECK(0, test_load(&arg->hits) == 1);
        keel_vthread_scope_cancel(arg->scope);
        arg->io_canceled_after_parent = keel_cancel_is_canceled(keel_task_io_cancel());
        CHECK(0, test_load(&arg->hits) == 1);
        keel_cancel_unsubscribe(sub);
    } else if (arg->mode == 1) {
        keel_cancel_subscription_t* sub = keel_cancel_subscribe(parent_io, count_cancel, &arg->hits);
        CHECK(0, sub != NULL);
        CHECK(0, test_load(&arg->hits) == 0);
        keel_vthread_scope_cancel(arg->scope);
        arg->io_canceled_after_parent = keel_cancel_is_canceled(keel_task_io_cancel());
        CHECK(0, test_load(&arg->hits) == 1);
        keel_task_cancel_current();
        arg->io_canceled_after_self = keel_cancel_is_canceled(keel_task_io_cancel());
        CHECK(0, test_load(&arg->hits) == 1);
        keel_cancel_unsubscribe(sub);
    } else {
        keel_task_cancel_current();
        keel_cancel_subscription_t* sub = keel_cancel_subscribe(parent_io, count_cancel, &arg->hits);
        arg->sub_was_null = (sub == NULL);
        arg->io_canceled_after_self = keel_cancel_is_canceled(keel_task_io_cancel());
        if (sub) keel_cancel_unsubscribe(sub);
    }

    test_semaphore_post(&arg->done);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_io_cancel_parent_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_io_cancel_parent_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlIoCancelParentFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlIoCancelParentArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_io_cancel_parent_resume, sl_io_cancel_parent_destroy,
                         "sl_io_cancel_parent", sizeof(*f), flags);
    return &f->hdr;
}

static void test_stackless_io_cancel_under_parent_token(void) {
    for (int mode = 0; mode < 3; ++mode) {
        int64_t mgr = keel_vthread_isolated_create(2, 64);
        CHECK(0, mgr != 0);
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        CHECK(0, scope != 0);

        SlIoCancelParentArg arg;
        memset(&arg, 0, sizeof(arg));
        arg.mode = mode;
        arg.scope = scope;
        test_init(&arg.hits, 0);
        test_semaphore_init(&arg.done);

        CHECK(0, keel_vscope_spawn_stackless(scope, sl_io_cancel_parent_init, &arg, NULL) == KEEL_SPAWN_OK);
        CHECK(0, test_semaphore_wait(&arg.done, (uint64_t)after(5 * second)));
        CHECK(0, keel_vthread_scope_join(scope) == (mode == 2 ? 0 : -1));

        CHECK(0, !arg.io_canceled_before);
        if (mode == 0) {
            CHECK(0, arg.io_canceled_after_self && !arg.parent_canceled_after_self &&
                  arg.io_canceled_after_parent && test_load(&arg.hits) == 1);
        } else if (mode == 1) {
            CHECK(0, arg.io_canceled_after_parent && arg.io_canceled_after_self &&
                  test_load(&arg.hits) == 1);
        } else {
            CHECK(0, arg.sub_was_null && arg.io_canceled_after_self && test_load(&arg.hits) == 1);
        }

        keel_vthread_scope_destroy(scope);
        CHECK(0, keel_vthread_destroy_checked(mgr) == 0);
        test_semaphore_destroy(&arg.done);
    }
}

typedef struct {
    keel_cancel_state_t token;
    keel_cancel_state_t* task_tok;
    keel_cancel_subscription_t* subscription;
    TEST_ATOMIC(int) hits;
    int mode; /* 0: trigger external, 1: trigger retained task_tok, 2: subscribe directly to io_cancel */
} SlSubOutlivesArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlSubOutlivesArg* arg;
} SlSubOutlivesFrame;

static int32_t sl_sub_outlives_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    SlSubOutlivesFrame* f = (SlSubOutlivesFrame*)h;
    SlSubOutlivesArg* arg = f->arg;
    if (arg->mode == 1) {
        arg->task_tok = keel_task_stackless_cancel_retain();
        CHECK(0, arg->task_tok != NULL);
        arg->subscription = keel_cancel_subscribe(&arg->token, count_cancel, &arg->hits);
    } else if (arg->mode == 2) {
        keel_cancel_state_t* io_tok = keel_task_io_cancel();
        CHECK(0, io_tok != NULL);
        arg->task_tok = keel_task_stackless_cancel_retain();
        CHECK(0, arg->task_tok == io_tok);
        arg->subscription = keel_cancel_subscribe(io_tok, count_cancel, &arg->hits);
    } else {
        arg->subscription = keel_cancel_subscribe(&arg->token, count_cancel, &arg->hits);
    }
    CHECK(0, arg->subscription != NULL);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_sub_outlives_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_sub_outlives_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlSubOutlivesFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlSubOutlivesArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_sub_outlives_resume, sl_sub_outlives_destroy,
                         "sl_sub_outlives", sizeof(*f), flags);
    return &f->hdr;
}

static void test_stackless_cancel_subscription_outlives_task(void) {
    for (int mode = 0; mode < 3; ++mode) {
        SlSubOutlivesArg arg;
        memset(&arg, 0, sizeof(arg));
        arg.mode = mode;
        test_init(&arg.hits, 0);
        keel_cancel_init(&arg.token, NULL, 0);
        keel_sl_sched_t* sched = keel_sl_sched_create_local(16);
        CHECK(0, sched != NULL);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_sub_outlives_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        /* Destroy scheduler so task & cold state are completely reclaimed BEFORE unsubscribe/trigger. */
        keel_sl_sched_destroy(sched);
        CHECK(0, arg.subscription != NULL);
        CHECK(0, test_load(&arg.hits) == 0);
        if (mode == 0) {
            /* Trigger external token and unsubscribe; secondary registration must not UAF cold. */
            keel_cancel_trigger(&arg.token);
            CHECK(0, test_load(&arg.hits) == 1);
            keel_cancel_unsubscribe(arg.subscription);
        } else {
            /* Trigger retained stackless task cancel token after task retirement! */
            keel_cancel_trigger(arg.task_tok);
            CHECK(0, test_load(&arg.hits) == 1);
            keel_cancel_unsubscribe(arg.subscription);
            keel_task_stackless_cancel_release(arg.task_tok);
        }
    }
}

typedef struct {
    keel_mpmc_chan_t* chan;
    keel_cancel_state_t* overall_cancel;
    TestSemaphore armed;
    TEST_ATOMIC(int) canceller_done;
    keel_task_ctx_t* observed_ctx;
    int64_t value;
    size_t winner;
    int32_t status;
} SlBlockingSelectCancelArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlBlockingSelectCancelArg* arg;
} SlBlockingSelectCancelFrame;

static int32_t sl_blocking_select_cancel_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlBlockingSelectCancelFrame* f = (SlBlockingSelectCancelFrame*)h;
    SlBlockingSelectCancelArg* arg = f->arg;
    arg->observed_ctx = ctx;
    keel_select_arm_t arm = SELECT_RECV(arg->chan, &arg->value);
    test_semaphore_post(&arg->armed);
    arg->status = keel_select_wait(&arm, 1, arg->overall_cancel, 0, &arg->winner);
    if (!test_load(&arg->canceller_done)) {
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER,
                                   keel_monotonic_now_ns() + 1000000ULL, NULL, NULL);
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_blocking_select_cancel_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_blocking_select_cancel_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlBlockingSelectCancelFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlBlockingSelectCancelArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_blocking_select_cancel_resume, sl_blocking_select_cancel_destroy,
                         "sl_blocking_select_cancel", sizeof(*f), flags);
    return &f->hdr;
}

static void sl_blocking_select_canceller(void* raw) {
    SlBlockingSelectCancelArg* arg = (SlBlockingSelectCancelArg*)raw;
    CHECK(0, test_semaphore_wait(&arg->armed, (uint64_t)after(5 * second)));
    sleep_ms(20);
    CHECK(0, arg->observed_ctx != NULL);
    keel_task_ctx_notify_canceled(arg->observed_ctx);
    test_store(&arg->canceller_done, 1);
}

static void test_stackless_blocking_select_task_cancel(void) {
    for (int with_token = 0; with_token < 2; ++with_token) {
        SlBlockingSelectCancelArg arg;
        memset(&arg, 0, sizeof(arg));
        arg.chan = keel_mpmc_chan_create(1);
        CHECK(0, arg.chan != NULL);
        CANCEL_TOKEN(parent_tok, 0);
        arg.overall_cancel = with_token ? &parent_tok : NULL;
        arg.value = -1;
        arg.winner = 999;
        arg.status = -1;
        test_semaphore_init(&arg.armed);
        test_init(&arg.canceller_done, 0);

        keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
        CHECK(0, sched != NULL);
        keel_os_thread_t canceller = start_thread(sl_blocking_select_canceller, &arg);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_blocking_select_cancel_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        keel_os_thread_join(canceller);
        keel_sl_sched_destroy(sched);

        CHECK(0, arg.status == KEEL_SYNC_WAIT_CANCELED &&
              arg.winner == KEEL_SELECT_NO_ARM && arg.value == -1);
        if (with_token) keel_cancel_trigger(&parent_tok);
        keel_mpmc_chan_destroy(arg.chan);
        test_semaphore_destroy(&arg.armed);
    }
}

typedef struct {
    keel_completion_t comp;
    keel_cancel_state_t* cancel;
    bool shielded;
    uint64_t shield;
    TestSemaphore armed;
    TEST_ATOMIC(int) canceller_done;
    keel_task_ctx_t* observed_ctx;
    int32_t status;
    bool suspended;
} SlCompCancelArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlCompCancelArg* arg;
} SlCompCancelFrame;

static int32_t sl_comp_cancel_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlCompCancelFrame* f = (SlCompCancelFrame*)h;
    SlCompCancelArg* arg = f->arg;
    if (h->state == 0) {
        h->state = 1;
        arg->observed_ctx = ctx;
        if (arg->shielded) arg->shield = keel_cancel_shield_enter(5 * second);
        keel_coro_frame_hdr_t* child = keel_sl_completion_wait_init(
            ctx, &arg->comp, arg->cancel, 0, &arg->status);
        if (child) {
            arg->suspended = true;
            test_semaphore_post(&arg->armed);
            return KEEL_POLL_TAILCALL;
        }
        test_semaphore_post(&arg->armed);
    }
    if (arg->shielded) {
        keel_cancel_shield_leave(arg->shield);
        arg->shielded = false;
    }
    if (!test_load(&arg->canceller_done)) {
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER,
                                   keel_monotonic_now_ns() + 1000000ULL, NULL, NULL);
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_comp_cancel_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_comp_cancel_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlCompCancelFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlCompCancelArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_comp_cancel_resume, sl_comp_cancel_destroy,
                         "sl_comp_cancel", sizeof(*f), flags);
    return &f->hdr;
}

static void sl_comp_canceller(void* raw) {
    SlCompCancelArg* arg = (SlCompCancelArg*)raw;
    CHECK(0, test_semaphore_wait(&arg->armed, (uint64_t)after(5 * second)));
    sleep_ms(10);
    CHECK(0, arg->observed_ctx != NULL);
    keel_task_ctx_notify_canceled(arg->observed_ctx);
    if (arg->shielded) {
        sleep_ms(15);
        keel_completion_complete(&arg->comp);
    }
    test_store(&arg->canceller_done, 1);
}

static void test_stackless_completion_wait_task_cancel(void) {
    CHECK(0, kova_sl_wait_state_size() == 432u);
    /* mode 0: no explicit token; mode 1: uncanceled token; mode 2: shielded (uninterruptible) */
    for (int mode = 0; mode < 3; ++mode) {
        SlCompCancelArg arg;
        memset(&arg, 0, sizeof(arg));
        keel_completion_init(&arg.comp);
        CANCEL_TOKEN(parent_tok, 0);
        arg.cancel = (mode == 1) ? &parent_tok : NULL;
        arg.shielded = (mode == 2);
        arg.status = -1;
        test_semaphore_init(&arg.armed);
        test_init(&arg.canceller_done, 0);

        keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
        CHECK(0, sched != NULL);
        keel_os_thread_t canceller = start_thread(sl_comp_canceller, &arg);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_comp_cancel_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        keel_os_thread_join(canceller);
        keel_sl_sched_destroy(sched);

        CHECK(0, arg.suspended);
        if (mode == 2) {
            CHECK(0, arg.status == KEEL_WAIT_OK);
        } else {
            CHECK(0, arg.status == KEEL_SYNC_WAIT_CANCELED);
        }
        if (mode == 1) keel_cancel_trigger(&parent_tok);
        test_semaphore_destroy(&arg.armed);
    }
}

typedef struct {
    keel_task_ctx_t* ctx;
    TestSemaphore go;
    TEST_ATOMIC(int) canceller_done;
    bool visible_immediately;
} SlCancelVisArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    SlCancelVisArg* arg;
} SlCancelVisFrame;

static void sl_cancel_vis_racer(void* raw) {
    SlCancelVisArg* arg = (SlCancelVisArg*)raw;
    CHECK(0, test_semaphore_wait(&arg->go, (uint64_t)after(5 * second)));
    keel_task_ctx_notify_canceled(arg->ctx);
    test_store(&arg->canceller_done, 1);
}

static int32_t sl_cancel_vis_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    SlCancelVisFrame* f = (SlCancelVisFrame*)h;
    SlCancelVisArg* arg = f->arg;
    if (h->state == 0) {
        h->state = 1;
        /* Materialize cold/cancel box before racing remote notify vs cancel_current(). */
        keel_cancel_state_t* tok = keel_task_io_cancel();
        CHECK(0, tok != NULL && !keel_cancel_is_canceled(tok));
        arg->ctx = ctx;
        test_semaphore_post(&arg->go);
        keel_task_cancel_current();
        /* MUST be visible in the cancel registry immediately upon synchronous return. */
        arg->visible_immediately = keel_cancel_is_canceled(keel_task_io_cancel());
    }
    if (!test_load(&arg->canceller_done)) {
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER,
                                   keel_monotonic_now_ns() + 1000000ULL, NULL, NULL);
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_cancel_vis_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_cancel_vis_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    SlCancelVisFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (SlCancelVisArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sl_cancel_vis_resume, sl_cancel_vis_destroy,
                         "sl_cancel_vis", sizeof(*f), flags);
    return &f->hdr;
}

static void test_stackless_cancel_current_visible_under_race(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
    CHECK(0, sched != NULL);
    for (int i = 0; i < 64; ++i) {
        SlCancelVisArg arg;
        memset(&arg, 0, sizeof(arg));
        test_semaphore_init(&arg.go);
        test_init(&arg.canceller_done, 0);
        keel_os_thread_t racer = start_thread(sl_cancel_vis_racer, &arg);
        CHECK(0, keel_sl_sched_spawn_frame(sched, sl_cancel_vis_init, &arg, NULL) == 0);
        CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
        keel_os_thread_join(racer);
        CHECK(0, arg.visible_immediately);
        test_semaphore_destroy(&arg.go);
    }
    keel_sl_sched_destroy(sched);
}

typedef struct {
    int tid;
    int iters;
    keel_cancel_state_t* tokens;
    size_t token_count;
    TEST_ATOMIC(int) start;
    uint64_t ops;
} CancelShardBenchArg;

typedef struct {
    keel_cancel_state_t* target;
    TEST_ATOMIC(int) hits;
} CancelCascadeArg;

static void cascade_trigger_cb(void* raw) {
    CancelCascadeArg* c = (CancelCascadeArg*)raw;
    test_fetch_add(&c->hits, 1);
    if (c->target) keel_cancel_trigger(c->target);
}

extern void keel_carrier_spin_yield(void);

static void cancel_shard_bench_worker(void* raw) {
    CancelShardBenchArg* arg = (CancelShardBenchArg*)raw;
    while (!test_load(&arg->start)) { keel_carrier_spin_yield(); }
    uint64_t ops = 0;
    TEST_ATOMIC(int) dummy;
    test_init(&dummy, 0);
    for (int i = 0; i < arg->iters; ++i) {
        keel_cancel_state_t* tok = &arg->tokens[(size_t)i % arg->token_count];
        keel_cancel_subscription_t* sub = keel_cancel_subscribe(tok, count_cancel, &dummy);
        CHECK(0, sub != NULL);
        CHECK(0, !keel_cancel_is_canceled(tok));
        keel_cancel_unsubscribe(sub);
        ops += 3;
    }
    arg->ops = ops;
}

typedef struct {
    keel_cancel_state_t* ext;
    bool self_cancel;
    TEST_ATOMIC(int) hits;
    TEST_ATOMIC(int) subscribed;
} CancelShardSlArg;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    CancelShardSlArg* arg;
} CancelShardSlFrame;

static int32_t cancel_shard_sl_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    CancelShardSlFrame* f = (CancelShardSlFrame*)h;
    CancelShardSlArg* arg = f->arg;
    keel_cancel_subscription_t* sub = keel_cancel_subscribe(arg->ext, count_cancel, &arg->hits);
    CHECK(0, sub != NULL);
    test_store(&arg->subscribed, 1);
    if (arg->self_cancel) {
        keel_task_cancel_current();
        CHECK(0, test_load(&arg->hits) == 1);
    } else {
        uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
        while (!keel_cancel_is_canceled(arg->ext) && keel_monotonic_now_ns() < dl) {
            keel_carrier_spin_yield();
        }
        CHECK(0, keel_cancel_is_canceled(arg->ext));
    }
    keel_cancel_unsubscribe(sub);
    CHECK(0, test_load(&arg->hits) == 1);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t cancel_shard_sl_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* cancel_shard_sl_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    CancelShardSlFrame* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(0, f != NULL);
    memset(f, 0, sizeof(*f));
    f->arg = (CancelShardSlArg*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, cancel_shard_sl_resume, cancel_shard_sl_destroy,
                         "cancel_shard_sl", sizeof(*f), flags);
    return &f->hdr;
}

static void test_sharded_cancel_stress_and_throughput(void) {
    enum { NTHREADS = 8, TOKENS_PER_THREAD = 16, ITERS = 4000 };
    keel_cancel_state_t* all_tokens = calloc(NTHREADS * TOKENS_PER_THREAD, sizeof(*all_tokens));
    CHECK(0, all_tokens != NULL);
    for (size_t i = 0; i < NTHREADS * TOKENS_PER_THREAD; ++i) {
        keel_cancel_init(&all_tokens[i], NULL, 0);
    }

    /* Phase A: 8 threads x distinct tokens measuring sharded attach/is_canceled/detach throughput. */
    CancelShardBenchArg args[NTHREADS];
    keel_os_thread_t threads[NTHREADS];
    for (int t = 0; t < NTHREADS; ++t) {
        memset(&args[t], 0, sizeof(args[t]));
        args[t].tid = t;
        args[t].iters = ITERS;
        args[t].tokens = &all_tokens[t * TOKENS_PER_THREAD];
        args[t].token_count = TOKENS_PER_THREAD;
        test_init(&args[t].start, 0);
        threads[t] = start_thread(cancel_shard_bench_worker, &args[t]);
    }
    const uint64_t t0 = keel_monotonic_now_ns();
    for (int t = 0; t < NTHREADS; ++t) test_store(&args[t].start, 1);
    uint64_t total_ops = 0;
    for (int t = 0; t < NTHREADS; ++t) {
        keel_os_thread_join(threads[t]);
        total_ops += args[t].ops;
    }
    const uint64_t elapsed_ns = keel_monotonic_now_ns() - t0;
    const double mops = elapsed_ns > 0 ? ((double)total_ops / ((double)elapsed_ns / 1e3)) : 0.0;
    fprintf(stderr, "cancel_shard_bench: threads=%d ops=%llu elapsed_ms=%.2f throughput=%.2f Mops/s\n",
            NTHREADS, (unsigned long long)total_ops, (double)elapsed_ns / 1e6, mops);
    free(all_tokens);

    /* Phase B: Parent-child tree propagation + shielded child isolation + cross-shard cascade callback. */
    for (int round = 0; round < 64; ++round) {
        keel_cancel_state_t root, child, shielded_child, other_root;
        keel_cancel_init(&root, NULL, 0);
        keel_cancel_init(&child, &root, 0);
        keel_cancel_init_shielded(&shielded_child, 0);
        keel_cancel_init(&other_root, NULL, 0);

        CancelCascadeArg c_child = {.target = &other_root};
        CancelCascadeArg c_other = {.target = NULL};
        CancelCascadeArg c_shield = {.target = NULL};
        test_init(&c_child.hits, 0);
        test_init(&c_other.hits, 0);
        test_init(&c_shield.hits, 0);

        keel_cancel_subscription_t* s_child = keel_cancel_subscribe(&child, cascade_trigger_cb, &c_child);
        keel_cancel_subscription_t* s_other = keel_cancel_subscribe(&other_root, cascade_trigger_cb, &c_other);
        keel_cancel_subscription_t* s_shield = keel_cancel_subscribe(&shielded_child, cascade_trigger_cb, &c_shield);
        CHECK(0, s_child && s_other && s_shield);

        keel_cancel_trigger(&root);
        CHECK(0, keel_cancel_is_canceled(&root));
        CHECK(0, keel_cancel_is_canceled(&child));
        CHECK(0, keel_cancel_is_canceled(&other_root));
        CHECK(0, !keel_cancel_is_canceled(&shielded_child));
        CHECK(0, test_load(&c_child.hits) == 1 && test_load(&c_other.hits) == 1 && test_load(&c_shield.hits) == 0);

        keel_cancel_unsubscribe(s_child);
        keel_cancel_unsubscribe(s_other);
        keel_cancel_unsubscribe(s_shield);
    }

    /* Phase C: 8 concurrent stackless tasks with cross-shard dual primary+secondary subscriptions. */
    keel_cancel_state_t ext_tokens[NTHREADS];
    CancelShardSlArg sl_args[NTHREADS];
    keel_sl_sched_t* sched = keel_sl_sched_create(4, 0);
    CHECK(0, sched != NULL);
    for (int i = 0; i < NTHREADS; ++i) {
        keel_cancel_init(&ext_tokens[i], NULL, 0);
        memset(&sl_args[i], 0, sizeof(sl_args[i]));
        sl_args[i].ext = &ext_tokens[i];
        sl_args[i].self_cancel = (i < NTHREADS / 2);
        test_init(&sl_args[i].hits, 0);
        test_init(&sl_args[i].subscribed, 0);
        CHECK(0, keel_sl_sched_spawn_frame(sched, cancel_shard_sl_init, &sl_args[i], NULL) == 0);
    }
    const uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
    for (int i = NTHREADS / 2; i < NTHREADS; ++i) {
        while (!test_load(&sl_args[i].subscribed) && keel_monotonic_now_ns() < dl) {
            keel_carrier_spin_yield();
        }
        keel_cancel_trigger(&ext_tokens[i]);
    }
    CHECK(0, keel_sl_sched_wait_idle(sched, after(5 * second)) == 1);
    keel_sl_sched_destroy(sched);
}

typedef struct {
    keel_cancel_state_t tokens[8];
    keel_exec_rec_t* exec;
    TestSemaphore ready;
    TEST_ATOMIC(int) cancel_issued;
    TEST_ATOMIC(int) hits[8];
} CarrierScanRaceArg;

static void carrier_scan_race_task(void* raw) {
    CarrierScanRaceArg* arg = (CarrierScanRaceArg*)raw;
    arg->exec = keel_task_current_exec();
    CHECK(0, arg->exec != NULL);
    keel_cancel_subscription_t* subs[8];
    memset(subs, 0, sizeof(subs));
    test_semaphore_post(&arg->ready);
    /* Attach across 8 distinct tokens (likely distinct shards) concurrently with cancel scan. */
    for (int i = 0; i < 8; ++i) {
        subs[i] = keel_cancel_subscribe(&arg->tokens[i], count_cancel, &arg->hits[i]);
    }
    const uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
    while (!test_load(&arg->cancel_issued) && keel_monotonic_now_ns() < dl) {
        keel_carrier_spin_yield();
    }
    for (int i = 0; i < 8; ++i) {
        if (subs[i]) {
            keel_cancel_unsubscribe(subs[i]);
        }
        /* Every subscription attached before or during carrier cancel must observe hit == 1. */
        CHECK(0, test_load(&arg->hits[i]) == 1);
    }
}

static void carrier_scan_race_canceller(void* raw) {
    CarrierScanRaceArg* arg = (CarrierScanRaceArg*)raw;
    CHECK(0, test_semaphore_wait(&arg->ready, (uint64_t)after(5 * second)));
    keel_task_cancel_exec(arg->exec);
    test_store(&arg->cancel_issued, 1);
}

static void test_sharded_cancel_carrier_attach_vs_scan_race(void) {
    keel_ws_sched_t* ws = keel_ws_sched_create(2, 0);
    CHECK(0, ws != NULL);
    for (int round = 0; round < 64; ++round) {
        CarrierScanRaceArg arg;
        memset(&arg, 0, sizeof(arg));
        for (int i = 0; i < 8; ++i) {
            keel_cancel_init(&arg.tokens[i], NULL, 0);
            test_init(&arg.hits[i], 0);
        }
        test_semaphore_init(&arg.ready);
        test_init(&arg.cancel_issued, 0);
        keel_os_thread_t canceller = start_thread(carrier_scan_race_canceller, &arg);
        SPAWN_WS(0, ws, carrier_scan_race_task, &arg);
        WS_IDLE(0, ws, after(5 * second));
        keel_os_thread_join(canceller);
        test_semaphore_destroy(&arg.ready);
    }
    keel_ws_sched_destroy(ws);
}

int main(void) {
    const char* selected = getenv("KOVA_SYNC_TEST");
    if (selected && strcmp(selected, "select_budget") == 0) {
        test_stackless_select_frame_budget();
        return 1;
    }
    if (selected && strcmp(selected, "select_cancel") == 0) {
        test_stackless_select_cancel_descriptor_lifetime();
        return 0;
    }
    if (selected && strcmp(selected, "cancel_shard") == 0) {
        test_sharded_cancel_stress_and_throughput();
        test_sharded_cancel_carrier_attach_vs_scan_race();
        return 0;
    }
    if (selected && strcmp(selected, "m5_bug4") == 0) {
        test_stackless_select_task_cancel_propagation();
        test_stackless_io_cancel_under_parent_token();
        test_stackless_cancel_subscription_outlives_task();
        test_stackless_blocking_select_task_cancel();
        test_stackless_completion_wait_task_cancel();
        test_stackless_cancel_current_visible_under_race();
        return 0;
    }
    test_mutex_owners();
#if !defined(_WIN32)
    test_shared_lock_auto_poisoning();
#endif
    test_rwlock_read_trap_cleanup();
    test_cancel_subscriptions(); test_sticky_cancel_and_shields(); test_cancel_subscription_outlives_task();
    test_task_cancel_after_triggering_current_token(); test_task_scope_guard(); test_task_scope_guard_native_unwind(); test_isolate_call_unwind_double_panic_and_poison();
    run_transfer(&cross_carrier, 7); run_transfer(&vyukov, 8); test_mpmc_exact_capacity(); test_mpmc_close_wakes_parked();
    run_transfer(&bounded_capacity, 1); run_transfer(&bounded_capacity, 3); run_transfer(&close_race, 1); run_transfer(&close_race, 3);
    test_mpmc_select_lock_free_wakeup(); test_select_arms(); test_select_fast_path(); test_select_rendezvous();
    test_select_stress(false); test_select_races(false); test_select_races(true);
    test_ordered_select_explicit_deadline(); test_tick_free_expired_scope_cancel(); test_abi_select_pre_ready();
    test_abi_select_inline_fast_path(); test_abi_select_inline_ex_channel_fast_path(); test_abi_select_closed();
    test_abi_select_ticks(); test_abi_select_cancellation(); test_abi_select_cross_carrier();
    test_channel_families(); test_lock_handoffs(); test_comutex_contention();
    test_once_retry(false, false); test_once_retry(true, false); test_once_retry(true, true);
    test_once_live_cleanup(false); test_once_live_cleanup(true);
    test_singleflight_and_once_map();
    test_suspended_singleflight(false); test_suspended_singleflight(true);
    test_scope_cleanup(false); test_scope_deadlines(); test_scope_exit_races(); test_scope_cleanup(true);
    test_legacy_scope_outcomes(); test_canceled_scope_join_error();
    test_cold_render_concurrently(); test_cold_allocation_failure();
    test_mpmc_wait_op_arm(); test_mpmc_arm_rendezvous_retire(); test_reserved_select_group(true); test_reserved_select_group(false);
    test_reserved_select_registration_order(); test_buffered_direct_handoff_fifo(); test_select_stress(true); test_wait_gate_contention();
    test_stackless_select_cancel_descriptor_lifetime();
    test_stackless_uninterruptible_drains();
    test_stackless_scope_cancel_linked_park();
    test_stackless_select_task_cancel_propagation();
    test_stackless_io_cancel_under_parent_token();
    test_stackless_cancel_subscription_outlives_task();
    test_stackless_blocking_select_task_cancel();
    test_stackless_completion_wait_task_cancel();
    test_stackless_cancel_current_visible_under_race();
    test_sharded_cancel_stress_and_throughput();
    test_sharded_cancel_carrier_attach_vs_scan_race();
    return 0;
}
