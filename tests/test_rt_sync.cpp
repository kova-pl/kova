#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_keel_abi.h"

#include <array>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <functional>
#include <semaphore>
#include <thread>
#include <vector>

#if !defined(_WIN32)
#include <new>
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

static void check(bool condition, const char* message) {
    if (condition) return;
    std::fprintf(stderr, "%s\n", message);
    std::abort();
}

static void count_cancel(void* arg) {
    ++*static_cast<std::atomic<int>*>(arg);
}

static void test_cancel_subscriptions() {
    keel_cancel_state_t root, branch, shield;
    keel_cancel_init(&root, nullptr, 0);
    keel_cancel_init(&branch, &root, 0);
    keel_cancel_init_shielded(&shield, 0);
    std::array<keel_cancel_state_t, 40> leaves;
    std::array<keel_cancel_subscription_t*, 40> subscriptions;
    std::atomic<int> hits{0};
    for (size_t i = 0; i < leaves.size(); ++i) {
        keel_cancel_init(&leaves[i], &branch, 0);
        subscriptions[i] = keel_cancel_subscribe(&leaves[i], count_cancel, &hits);
        check(subscriptions[i] != nullptr, "subscribe before cancel");
    }
    keel_cancel_unsubscribe(subscriptions.front());
    auto* shield_subscription = keel_cancel_subscribe(&shield, count_cancel, &hits);
    std::thread ancestor([&] { keel_cancel_trigger(&root); });
    std::thread descendant([&] { keel_cancel_trigger(&branch); });
    ancestor.join();
    descendant.join();
    check(hits == 39, "concurrent ancestor cancellation notifies each live descendant once");
    check(!keel_cancel_is_canceled(&shield), "shielded state remains active");
    keel_cancel_unsubscribe(shield_subscription);
    for (size_t i = 1; i < leaves.size(); ++i) keel_cancel_unsubscribe(subscriptions[i]);
    check(keel_cancel_subscribe(&leaves.front(), count_cancel, &hits) == nullptr && hits == 40,
          "subscription observes cancellation after registration closes");
}

static constexpr int64_t second = 1'000'000'000;

static int64_t after(int64_t ns) {
    return static_cast<int64_t>(keel_monotonic_now_ns()) + ns;
}

static void announce_park(void* arg, keel_switch_stage_t stage) {
    if (stage == KEEL_SWITCH_BEFORE_PARK) keel_completion_signal(static_cast<keel_completion_t*>(arg));
}

static constexpr int item_count = 6'000;
static constexpr int producer_count = 6;

struct ChannelStress {
    keel_mpmc_chan_t* channel = keel_mpmc_chan_create(7);
    std::array<std::atomic<unsigned>, item_count> seen{};
    std::atomic<int> producers_left{producer_count};
    std::atomic<int> received{0};
    std::atomic<int64_t> checksum{0};
};

struct Producer {
    ChannelStress& stress;
    int index;
};

static void produce(void* arg) {
    auto& producer = *static_cast<Producer*>(arg);
    auto& stress = producer.stress;
    for (int i = producer.index; i < item_count; i += producer_count) {
        check(keel_mpmc_chan_send_wait(stress.channel, i, nullptr, after(15 * second)) == KEEL_WAIT_OK,
              "cross-carrier send");
    }
    if (--stress.producers_left == 0) keel_mpmc_chan_close(stress.channel);
}

static void consume(void* arg) {
    auto& stress = *static_cast<ChannelStress*>(arg);
    int64_t value;
    while (true) {
        auto status = keel_mpmc_chan_recv_wait(stress.channel, &value, nullptr, after(15 * second));
        if (status == KEEL_SYNC_WAIT_CLOSED) return;
        check(status == KEEL_WAIT_OK && value >= 0 && value < item_count, "cross-carrier receive");
        check(stress.seen[value].fetch_add(1) == 0, "received duplicate");
        ++stress.received;
        stress.checksum += value;
    }
}

static void test_mpmc_cross_carrier() {
    ChannelStress stress;
    check(stress.channel, "create MPMC channel");
    auto* ws = keel_ws_sched_create(4, 0);
    auto* local = keel_local_sched_create(0);
    check(ws && local, "create channel test schedulers");
    std::array<Producer, producer_count> producers{{
        {stress, 0}, {stress, 1}, {stress, 2}, {stress, 3}, {stress, 4}, {stress, 5},
    }};
    std::vector<std::thread> threads;
    for (int i = 0; i < 2; ++i) {
        threads.emplace_back(produce, &producers[i]);
        threads.emplace_back(consume, &stress);
        check(keel_ws_sched_spawn(ws, produce, &producers[2 + i]) == KEEL_SPAWN_OK, "spawn WS producer");
        check(keel_ws_sched_spawn(ws, consume, &stress) == KEEL_SPAWN_OK, "spawn WS consumer");
        check(keel_local_sched_spawn(local, produce, &producers[4 + i]) == KEEL_SPAWN_OK, "spawn local producer");
        check(keel_local_sched_spawn(local, consume, &stress) == KEEL_SPAWN_OK, "spawn local consumer");
    }
    check(keel_local_sched_wait_idle(local, after(20 * second)), "local channel workload drains");
    for (auto& thread : threads) thread.join();
    check(keel_ws_sched_wait_idle(ws, after(20 * second)), "WS channel workload drains");
    check(stress.received == item_count && stress.checksum == int64_t{item_count} * (item_count - 1) / 2,
          "channel exact count and checksum");
    for (const auto& count : stress.seen) check(count == 1, "channel receives every unique value");
    keel_local_sched_destroy(local);
    keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(stress.channel);
}

static void test_mpmc_vyukov_stress() {
    constexpr int producers = 4;
    constexpr int consumers = 4;
    constexpr int per_producer = 30'000;
    constexpr int items = producers * per_producer;
    struct Stress {
        keel_mpmc_chan_t* channel = keel_mpmc_chan_create(8);
        std::array<std::atomic<unsigned>, items> seen{};
        std::atomic<int> producers_left{producers};
        std::atomic<int> received{0};
        std::atomic<int64_t> checksum{0};
    } stress;
    check(stress.channel, "create Vyukov stress channel");
    const int64_t deadline = after(30 * second);
    std::vector<std::thread> workers;
    for (int p = 0; p < producers; ++p) {
        workers.emplace_back([&stress, p, deadline] {
            for (int i = 0; i < per_producer; ++i) {
                const int64_t value = int64_t{p} * per_producer + i;
                check(keel_mpmc_chan_send_wait(stress.channel, value, nullptr, deadline) == KEEL_WAIT_OK,
                      "Vyukov stress send");
            }
            if (--stress.producers_left == 0) keel_mpmc_chan_close(stress.channel);
        });
    }
    for (int c = 0; c < consumers; ++c) {
        workers.emplace_back([&stress, deadline] {
            int64_t value;
            for (;;) {
                const auto status = keel_mpmc_chan_recv_wait(stress.channel, &value, nullptr, deadline);
                if (status == KEEL_SYNC_WAIT_CLOSED) return;
                check(status == KEEL_WAIT_OK && value >= 0 && value < items, "Vyukov stress receive");
                check(stress.seen[value].fetch_add(1) == 0, "Vyukov stress receives every value once");
                ++stress.received;
                stress.checksum += value;
            }
        });
    }
    for (auto& worker : workers) worker.join();
    check(stress.received == items && stress.checksum == int64_t{items} * (items - 1) / 2,
          "Vyukov stress transfers every item exactly once");
    for (const auto& count : stress.seen) check(count.load() == 1, "Vyukov stress has no duplicates");
    keel_mpmc_chan_destroy(stress.channel);
}

static void test_mpmc_exact_capacity() {
    for (size_t capacity : {size_t{1}, size_t{2}, size_t{3}, size_t{5}, size_t{7}, size_t{64}}) {
        auto* channel = keel_mpmc_chan_create(capacity);
        check(channel, "create exact-capacity channel");
        for (size_t i = 0; i < capacity; ++i) {
            check(keel_mpmc_chan_try_send(channel, static_cast<int64_t>(i)),
                  "buffered send within exact capacity");
        }
        check(!keel_mpmc_chan_try_send(channel, -1), "exact capacity rejects the next send");
        for (size_t i = 0; i < capacity; ++i) {
            int64_t value = -1;
            check(keel_mpmc_chan_try_recv(channel, &value) && value == static_cast<int64_t>(i),
                  "exact capacity preserves FIFO order");
        }
        int64_t empty = -1;
        check(!keel_mpmc_chan_try_recv(channel, &empty), "exact capacity drains to empty");

        for (size_t i = 0; i < capacity; ++i) {
            check(keel_mpmc_chan_try_send(channel, static_cast<int64_t>(i)), "refill exact capacity");
        }
        std::atomic<bool> returned{false};
        keel_wait_status_t status = 0;
        std::thread blocked([&] {
            status = keel_mpmc_chan_send_wait(channel, 999, nullptr, after(5 * second));
            returned = true;
        });
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
        check(!returned.load(), "send beyond exact capacity parks");
        int64_t value = -1;
        check(keel_mpmc_chan_try_recv(channel, &value) && value == 0, "freeing one slot keeps FIFO order");
        const int64_t wake_deadline = after(2 * second);
        while (!returned.load() && keel_monotonic_now_ns() < static_cast<uint64_t>(wake_deadline)) {
            std::this_thread::yield();
        }
        check(returned.load() && status == KEEL_WAIT_OK, "freeing a slot wakes the parked sender");
        blocked.join();
        for (size_t i = 1; i < capacity; ++i) {
            check(keel_mpmc_chan_try_recv(channel, &value) && value == static_cast<int64_t>(i),
                  "drain retained values after the wake");
        }
        check(keel_mpmc_chan_try_recv(channel, &value) && value == 999, "parked sender enqueued its value");
        keel_mpmc_chan_destroy(channel);
    }
}

static void test_mpmc_close_wakes_parked() {
    auto* channel = keel_mpmc_chan_create(2);
    check(channel && keel_mpmc_chan_try_send(channel, 1) && keel_mpmc_chan_try_send(channel, 2),
          "fill closed-wakeup channel");
    std::array<std::atomic<int>, 4> statuses{};
    std::vector<std::thread> senders;
    for (size_t i = 0; i < statuses.size(); ++i) {
        senders.emplace_back([&, i] {
            statuses[i] = keel_mpmc_chan_send_wait(channel, static_cast<int64_t>(100 + i), nullptr,
                                                   after(5 * second));
        });
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    keel_mpmc_chan_close(channel);
    for (auto& sender : senders) sender.join();
    for (const auto& status : statuses) {
        check(status.load() == KEEL_SYNC_WAIT_CLOSED, "close wakes every parked sender");
    }
    int64_t value = -1;
    check(keel_mpmc_chan_try_recv(channel, &value) && value == 1 &&
              keel_mpmc_chan_try_recv(channel, &value) && value == 2 &&
              !keel_mpmc_chan_try_recv(channel, &value),
          "receivers still drain committed values after close");
    keel_mpmc_chan_destroy(channel);
}

static void test_mpmc_capacity_stress(size_t capacity) {
    constexpr int producers = 3;
    constexpr int consumers = 3;
    constexpr int per_producer = 12'000;
    constexpr int items = producers * per_producer;
    struct Stress {
        keel_mpmc_chan_t* channel = nullptr;
        std::array<std::atomic<unsigned>, items> seen{};
        std::atomic<int> producers_left{producers};
        std::atomic<int> received{0};
        std::atomic<int64_t> checksum{0};
    } stress;
    stress.channel = keel_mpmc_chan_create(capacity);
    check(stress.channel, "create bounded-capacity stress channel");
    const int64_t deadline = after(20 * second);
    std::vector<std::thread> workers;
    for (int p = 0; p < producers; ++p) {
        workers.emplace_back([&stress, p, deadline] {
            for (int i = 0; i < per_producer; ++i) {
                const int64_t value = int64_t{p} * per_producer + i;
                check(keel_mpmc_chan_send_wait(stress.channel, value, nullptr, deadline) == KEEL_WAIT_OK,
                      "bounded-capacity send");
            }
            if (--stress.producers_left == 0) keel_mpmc_chan_close(stress.channel);
        });
    }
    for (int c = 0; c < consumers; ++c) {
        workers.emplace_back([&stress, deadline] {
            int64_t value;
            for (;;) {
                const auto status = keel_mpmc_chan_recv_wait(stress.channel, &value, nullptr, deadline);
                if (status == KEEL_SYNC_WAIT_CLOSED) return;
                check(status == KEEL_WAIT_OK && value >= 0 && value < items,
                      "bounded-capacity receive");
                check(stress.seen[value].fetch_add(1) == 0, "bounded-capacity receives every value once");
                ++stress.received;
                stress.checksum += value;
            }
        });
    }
    for (auto& worker : workers) worker.join();
    check(stress.received == items && stress.checksum == int64_t{items} * (items - 1) / 2,
          "bounded-capacity transfers every item exactly once");
    for (const auto& count : stress.seen) check(count.load() == 1, "bounded-capacity has no duplicates");
    keel_mpmc_chan_destroy(stress.channel);
}

static void test_mpmc_close_drains_accepted(size_t capacity) {
    constexpr int producers = 4;
    constexpr int consumers = 4;
    constexpr int per_producer = 50'000;
    constexpr int items = producers * per_producer;
    struct Stress {
        keel_mpmc_chan_t* channel = nullptr;
        std::array<std::atomic<unsigned>, items> seen{};
        /* 0 pending, 1 accepted, 2 closed, 3 unexpected status. */
        std::array<std::atomic<int>, items> status{};
        std::atomic<int> accepted{0};
        std::atomic<int> producers_left{producers};
        std::atomic<int> received{0};
        std::atomic<bool> start{false};
    } stress;
    stress.channel = keel_mpmc_chan_create(capacity);
    check(stress.channel, "create close-race channel");
    const int64_t deadline = after(20 * second);
    std::vector<std::thread> workers;
    for (int p = 0; p < producers; ++p) {
        workers.emplace_back([&stress, p, deadline] {
            while (!stress.start.load(std::memory_order_acquire)) std::this_thread::yield();
            for (int i = 0; i < per_producer; ++i) {
                const int index = p * per_producer + i;
                const auto status = keel_mpmc_chan_send_wait(stress.channel, index, nullptr, deadline);
                if (status == KEEL_WAIT_OK) {
                    stress.status[index].store(1, std::memory_order_relaxed);
                    stress.accepted.fetch_add(1, std::memory_order_relaxed);
                } else if (status == KEEL_SYNC_WAIT_CLOSED) {
                    stress.status[index].store(2, std::memory_order_relaxed);
                } else {
                    stress.status[index].store(3, std::memory_order_relaxed);
                }
            }
            stress.producers_left.fetch_sub(1, std::memory_order_acq_rel);
        });
    }
    std::thread closer([&stress] {
        while (!stress.start.load(std::memory_order_acquire)) std::this_thread::yield();
        while (stress.accepted.load(std::memory_order_relaxed) < 256 &&
               stress.producers_left.load(std::memory_order_acquire) != 0) {
            std::this_thread::yield();
        }
        keel_mpmc_chan_close(stress.channel);
    });
    for (int c = 0; c < consumers; ++c) {
        workers.emplace_back([&stress, deadline] {
            int64_t value;
            for (;;) {
                const auto status = keel_mpmc_chan_recv_wait(stress.channel, &value, nullptr, deadline);
                if (status == KEEL_SYNC_WAIT_CLOSED) return;
                check(status == KEEL_WAIT_OK && value >= 0 && value < items,
                      "close-race receive accepts only committed values");
                check(stress.seen[value].fetch_add(1) == 0, "close-race delivery is unique");
                stress.received.fetch_add(1, std::memory_order_relaxed);
            }
        });
    }
    stress.start.store(true, std::memory_order_release);
    closer.join();
    for (auto& worker : workers) worker.join();
    check(stress.producers_left.load() == 0, "close-race producers finished");
    check(stress.accepted.load() > 0, "close-race admitted at least one send");
    check(stress.received.load() == stress.accepted.load(),
          "close-race drains every accepted send");
    int accepted = 0;
    for (int i = 0; i < items; ++i) {
        const int status = stress.status[i].load(std::memory_order_relaxed);
        if (status == 1) {
            ++accepted;
            check(stress.seen[i].load() == 1, "close-race delivers each accepted value exactly once");
        } else if (status == 2) {
            check(stress.seen[i].load() == 0, "close-race never delivers a rejected value");
        } else {
            check(false, "close-race send neither succeeded nor observed closure");
        }
    }
    check(accepted == stress.accepted.load(), "close-race accepted status count matches");
    keel_mpmc_chan_destroy(stress.channel);
}

struct SelectWake {
    keel_mpmc_chan_t* first;
    keel_mpmc_chan_t* second;
    keel_completion_t parked;
    int64_t value = -1;
    size_t winner = KEEL_SELECT_NO_ARM;
    keel_wait_status_t status = 0;
    bool sending = false;
};

static void parked_select(void* arg) {
    auto& wake = *static_cast<SelectWake*>(arg);
    keel_select_arm_t arms[2]{
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {wake.first, &wake.value}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {wake.second, &wake.value}}},
    };
    if (wake.sending) {
        arms[0] = {.kind = KEEL_SELECT_SEND, .as = {.send = {wake.first, 11}}};
        arms[1] = {.kind = KEEL_SELECT_SEND, .as = {.send = {wake.second, 12}}};
    }
    keel_carrier_set_switch_observer(announce_park, &wake.parked);
    wake.status = keel_select_wait(arms, 2, nullptr, after(10 * second), &wake.winner);
    keel_carrier_set_switch_observer(nullptr, nullptr);
}

static void test_mpmc_select_lock_free_wakeup() {
    auto* ws = keel_ws_sched_create(2, 0);
    check(ws, "create select wakeup scheduler");
    auto* alpha = keel_mpmc_chan_create(1);
    auto* beta = keel_mpmc_chan_create(1);
    check(alpha && beta, "create select wakeup channels");
    for (bool sending : {false, true}) {
        if (sending) {
            check(keel_mpmc_chan_try_send(alpha, 0) && keel_mpmc_chan_try_send(beta, 0),
                  "occupy select send slots");
        }
        SelectWake wake{alpha, beta, {}, -1, KEEL_SELECT_NO_ARM, 0, sending};
        keel_completion_init(&wake.parked);
        check(keel_ws_sched_spawn(ws, parked_select, &wake) == KEEL_SPAWN_OK, "spawn parked select");
        check(keel_completion_wait(&wake.parked, nullptr, after(second)) == KEEL_WAIT_OK,
              "select parks before the producer runs");
        if (sending) {
            int64_t released = -1;
            check(keel_mpmc_chan_try_recv(beta, &released) && released == 0,
                  "free a select send slot from a plain thread");
        } else {
            check(keel_mpmc_chan_try_send(beta, 77), "plain send wakes a parked select receive");
        }
        check(keel_ws_sched_wait_idle(ws, after(2 * second)), "woken select completes");
        check(wake.status == KEEL_WAIT_OK, "locked-free wakeup completes the select");
        if (sending) {
            check(wake.winner == 1, "the freed channel's send arm wins");
            int64_t value = -1;
            check(keel_mpmc_chan_try_recv(beta, &value) && value == 12,
                  "the woken send arm enqueues its payload");
            check(keel_mpmc_chan_try_recv(alpha, &value) && value == 0,
                  "the losing send arm leaves its slot untouched");
        } else {
            check(wake.winner == 1 && wake.value == 77, "the woken receive arm returns its payload");
        }
        keel_mpmc_chan_close(alpha);
        keel_mpmc_chan_close(beta);
        alpha = keel_mpmc_chan_create(1);
        beta = keel_mpmc_chan_create(1);
        check(alpha && beta, "recreate select wakeup channels");
    }
    keel_mpmc_chan_destroy(alpha);
    keel_mpmc_chan_destroy(beta);
    keel_ws_sched_destroy(ws);
}

static void test_select_arms() {
    auto* left = keel_mpmc_chan_create(1);
    auto* right = keel_mpmc_chan_create(1);
    check(left && right, "create select channels");
    keel_completion_t completion;
    keel_completion_init(&completion);
    int64_t value = -1;
    size_t winner;
    const keel_select_arm_t both_sends[]{
        {.kind = KEEL_SELECT_SEND, .as = {.send = {left, 11}}},
        {.kind = KEEL_SELECT_SEND, .as = {.send = {right, 12}}},
    };
    check(keel_select_wait(both_sends, 2, nullptr, 0, &winner) == KEEL_WAIT_OK && winner < 2,
          "one ready send wins");
    auto* chosen = both_sends[winner].as.send.channel;
    auto* other = both_sends[1 - winner].as.send.channel;
    check(!keel_mpmc_chan_try_recv(other, nullptr), "losing send enqueues nothing");
    check(keel_mpmc_chan_try_recv(chosen, &value) && value == both_sends[winner].as.send.value,
          "winning send transfers its payload");
    check(keel_mpmc_chan_try_send(left, 11), "prime first channel");
    const keel_select_arm_t recv_or_done[]{
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {left, &value}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {right, &value}}},
        {.kind = KEEL_SELECT_COMPLETION, .as = {.completion = &completion}},
    };
    check(keel_select_wait(recv_or_done, 3, nullptr, 0, &winner) == KEEL_WAIT_OK && winner == 0 && value == 11,
          "only ready receive wins");
    std::thread signal([&] { keel_completion_signal(&completion); });
    check(keel_select_wait(recv_or_done, 3, nullptr, after(second), &winner) == KEEL_WAIT_OK && winner == 2,
          "completion arm wakes selection");
    signal.join();

    keel_cancel_state_t token;
    keel_cancel_init(&token, nullptr, 0);
    keel_cancel_trigger(&token);
    check(keel_mpmc_chan_try_send(left, 17), "prime canceled receive");
    const keel_select_arm_t cancel_or_recv[]{
        recv_or_done[0], {.kind = KEEL_SELECT_CANCEL, .as = {.cancel = &token}},
    };
    check(keel_select_wait(cancel_or_recv, 2, nullptr, 0, &winner) == KEEL_SYNC_WAIT_CANCELED && winner == 1,
          "already canceled arm wins without consuming");
    check(keel_mpmc_chan_try_recv(left, &value) && value == 17, "canceled receive preserves message");
    const keel_select_arm_t deadline_or_recv[]{
        recv_or_done[0], {.kind = KEEL_SELECT_DEADLINE, .as = {.deadline_ns = after(2'000'000)}},
    };
    check(keel_select_wait(deadline_or_recv, 2, nullptr, after(second), &winner) == KEEL_SYNC_WAIT_TIMED_OUT &&
          winner == 1, "earliest deadline arm reports its index");
    keel_mpmc_chan_close(left);
    check(keel_select_wait(recv_or_done, 1, nullptr, 0, &winner) == KEEL_SYNC_WAIT_CLOSED && winner == 0,
          "closed channel wins with closed status");
    keel_mpmc_chan_destroy(left);
    keel_mpmc_chan_destroy(right);
}

static void test_select_fast_path() {
    auto* left = keel_mpmc_chan_create(1);
    auto* right = keel_mpmc_chan_create(1);
    auto* empty = keel_mpmc_chan_create(1);
    check(left && right && empty, "create select fairness channels");
    check(keel_mpmc_chan_try_send(left, 1) && keel_mpmc_chan_try_send(right, 3), "prime ready channels");
    int64_t value = -1;
    keel_completion_t completed;
    keel_completion_init(&completed);
    keel_completion_signal(&completed);
    const keel_select_arm_t arms[]{
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {left, &value}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {empty, &value}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {empty, &value}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {right, &value}}},
        {.kind = KEEL_SELECT_COMPLETION, .as = {.completion = &completed}},
    };
    std::array<int, 5> hits{};
    size_t winner;
    for (int i = 0; i < 6'000; ++i) {
        check(keel_select_wait(arms, 5, nullptr, 0, &winner) == KEEL_WAIT_OK &&
              (winner == 0 || winner == 3 || winner == 4), "only a ready arm wins");
        ++hits[winner];
        if (winner != 4) {
            check(value == static_cast<int64_t>(winner == 0 ? 1 : 3) &&
                  keel_mpmc_chan_try_send(arms[winner].as.recv.channel, value),
                  "winning receive transfers exactly one message");
        }
    }
    for (size_t index : {0, 3, 4}) {
        check(hits[index] > 1'500 && hits[index] < 2'500, "ready arms win even with uneven spacing");
    }

    const auto expired = after(-1);
    const keel_select_arm_t deadline_arms[]{
        arms[0], arms[4], {.kind = KEEL_SELECT_DEADLINE, .as = {.deadline_ns = expired}},
    };
    value = -1;
    check(keel_select_wait(deadline_arms, 3, nullptr, 0, &winner) == KEEL_SYNC_WAIT_TIMED_OUT &&
          winner == 2 && value == -1, "expired arm wins before ready channel and completion");
    keel_cancel_state_t canceled;
    keel_cancel_init(&canceled, nullptr, 0);
    keel_cancel_trigger(&canceled);
    check(keel_select_wait(deadline_arms, 3, &canceled, expired, &winner) == KEEL_SYNC_WAIT_CANCELED &&
          winner == KEEL_SELECT_NO_ARM && value == -1, "whole cancellation wins before expired deadline");
    check(keel_mpmc_chan_recv_wait(left, &value, nullptr, expired) == KEEL_SYNC_WAIT_TIMED_OUT &&
          value == -1, "standalone deadline preserves a ready buffer");
    check(keel_mpmc_chan_try_recv(left, &value) && value == 1, "interrupted paths leave payload intact");
    keel_mpmc_chan_destroy(left);
    keel_mpmc_chan_destroy(right);
    keel_mpmc_chan_destroy(empty);
}

static void test_select_rendezvous() {
    auto* channel = keel_mpmc_chan_create(0);
    check(channel, "create rendezvous channel");
    int64_t value = -1;
    size_t winner;
    const keel_select_arm_t arms[]{
        {.kind = KEEL_SELECT_SEND, .as = {.send = {channel, 42}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {channel, &value}}},
    };
    check(!keel_mpmc_chan_try_send(channel, 1) && !keel_mpmc_chan_try_recv(channel, &value),
          "rendezvous channels cannot buffer");
    check(keel_select_wait(arms, 2, nullptr, after(2'000'000), &winner) == KEEL_SYNC_WAIT_TIMED_OUT &&
          winner == KEEL_SELECT_NO_ARM && value == -1, "opposite arms cannot match themselves");

    auto* ws = keel_ws_sched_create(4, 0);
    check(ws, "create rendezvous scheduler");
    struct Exchange {
        const keel_select_arm_t* arms;
        keel_completion_t parked;
        keel_cancel_state_t cancel;
        size_t winner;
        keel_wait_status_t status;
    };
    for (bool receive : {false, true}) {
        for (int i = 0; i < 16; ++i) {
            Exchange exchange{arms, {}, {}, KEEL_SELECT_NO_ARM, 0};
            keel_completion_init(&exchange.parked);
            keel_cancel_init(&exchange.cancel, nullptr, 0);
            value = -1;
            check(keel_ws_sched_spawn(ws, [](void* arg) {
                auto& ex = *static_cast<Exchange*>(arg);
                keel_carrier_set_switch_observer(announce_park, &ex.parked);
                ex.status = keel_select_wait(ex.arms, 2, &ex.cancel, after(second), &ex.winner);
                keel_carrier_set_switch_observer(nullptr, nullptr);
            }, &exchange) == KEEL_SPAWN_OK, "spawn rendezvous select");
            check(keel_completion_wait(&exchange.parked, nullptr, after(second)) == KEEL_WAIT_OK,
                  "opposite arms are registered before the external peer");
            std::thread canceler;
            if (i % 2 != 0) canceler = std::thread([&] { keel_cancel_trigger(&exchange.cancel); });
            int64_t received = -1;
            bool committed = receive ? keel_mpmc_chan_try_recv(channel, &received)
                                     : keel_mpmc_chan_try_send(channel, 70);
            if (canceler.joinable()) canceler.join();
            check(keel_ws_sched_wait_idle(ws, after(second)), "rendezvous select exits");
            if (committed) {
                check(exchange.status == KEEL_WAIT_OK && exchange.winner == (receive ? 0U : 1U) &&
                      (receive ? received == 42 && value == -1 : received == -1 && value == 70),
                      "rendezvous commits both participants once");
            } else {
                check(i % 2 != 0 && exchange.status == KEEL_SYNC_WAIT_CANCELED &&
                      exchange.winner == KEEL_SELECT_NO_ARM && received == -1 && value == -1,
                      "cancellation leaves both participants untouched");
            }
        }
    }
    keel_mpmc_chan_close(channel);
    check(keel_select_wait(arms, 2, nullptr, 0, &winner) == KEEL_SYNC_WAIT_CLOSED && winner < 2,
          "both directions observe a closed rendezvous channel");
    keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(channel);
}

static void test_select_four_workers() {
    constexpr int peers = 4;
    constexpr int items_per_peer = 20'000;
    constexpr int items = peers * items_per_peer;
    struct {
        keel_mpmc_chan_t* channels[2];
        std::array<std::atomic<unsigned>, items> seen{};
        int64_t deadline;
    } stress{{keel_mpmc_chan_create(64), keel_mpmc_chan_create(64)}, {}, after(15 * second)};
    using Stress = decltype(stress);
    struct Sender { Stress* stress; int offset; };
    std::array<Sender, peers> senders;
    auto* ws = keel_ws_sched_create(4, 0);
    check(ws && stress.channels[0] && stress.channels[1], "create four-worker select workload");
    for (int i = 0; i < peers; ++i) {
        senders[i] = {&stress, i * items_per_peer};
        check(keel_ws_sched_spawn(ws, [](void* arg) {
            auto& sender = *static_cast<Sender*>(arg);
            auto& run = *sender.stress;
            for (int j = 0; j < items_per_peer; ++j) {
                const keel_select_arm_t arms[]{
                    {.kind = KEEL_SELECT_SEND, .as = {.send = {run.channels[0], sender.offset + j}}},
                    {.kind = KEEL_SELECT_SEND, .as = {.send = {run.channels[1], sender.offset + j}}},
                };
                check(keel_select_wait(arms, 2, nullptr, run.deadline, nullptr) == KEEL_WAIT_OK,
                      "concurrent select sends once");
            }
        }, &senders[i]) == KEEL_SPAWN_OK, "spawn concurrent select sender");
        check(keel_ws_sched_spawn(ws, [](void* arg) {
            auto& run = *static_cast<Stress*>(arg);
            int64_t value;
            const keel_select_arm_t arms[]{
                {.kind = KEEL_SELECT_RECV, .as = {.recv = {run.channels[0], &value}}},
                {.kind = KEEL_SELECT_RECV, .as = {.recv = {run.channels[1], &value}}},
            };
            for (int j = 0; j < items_per_peer; ++j) {
                check(keel_select_wait(arms, 2, nullptr, run.deadline, nullptr) == KEEL_WAIT_OK &&
                      value >= 0 && value < items && run.seen[value].fetch_add(1) == 0,
                      "concurrent select receives one unique item");
            }
        }, &stress) == KEEL_SPAWN_OK, "spawn concurrent select receiver");
    }
    check(keel_ws_sched_wait_idle(ws, stress.deadline), "four-worker select workload drains");
    for (const auto& count : stress.seen) check(count == 1, "select receives every item");
    keel_ws_sched_destroy(ws);
    for (auto* channel : stress.channels) keel_mpmc_chan_destroy(channel);
}

struct SelectRace {
    keel_mpmc_chan_t* channels[2];
    keel_cancel_state_t cancel;
    keel_completion_t started;
    int64_t output = -1;
    size_t winner = KEEL_SELECT_NO_ARM;
    keel_wait_status_t status = 0;
    bool sending = false;
};

static void select_channels(void* arg) {
    auto& race = *static_cast<SelectRace*>(arg);
    keel_select_arm_t arms[]{
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {race.channels[0], &race.output}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {race.channels[1], &race.output}}},
        {.kind = KEEL_SELECT_CANCEL, .as = {.cancel = &race.cancel}},
        {.kind = KEEL_SELECT_DEADLINE, .as = {.deadline_ns = after(300'000)}},
    };
    if (race.sending) {
        arms[0] = {.kind = KEEL_SELECT_SEND, .as = {.send = {race.channels[0], 1}}};
        arms[1] = {.kind = KEEL_SELECT_SEND, .as = {.send = {race.channels[1], 2}}};
    }
    keel_completion_signal(&race.started);
    race.status = keel_select_wait(arms, 4, nullptr, 0, &race.winner);
}

static void supply_select_resource(keel_mpmc_chan_t* channel, int64_t value, bool sending) {
    if (sending) {
        int64_t removed = -1;
        check(keel_mpmc_chan_try_recv(channel, &removed) && removed == 0, "release occupied select send slot");
    } else {
        check(keel_mpmc_chan_try_send(channel, value), "racing send supplies a select receive");
    }
}

static void test_select_races(bool sending) {
    auto* ws = keel_ws_sched_create(4, 0);
    check(ws, "create select race scheduler");
    auto* left = keel_mpmc_chan_create(1);
    auto* right = keel_mpmc_chan_create(1);
    check(left && right, "create select race channels");
    for (int i = 0; i < 2'000; ++i) {
        SelectRace race{{left, right}, {}, {}};
        race.sending = sending;
        if (sending) {
            check(keel_mpmc_chan_try_send(left, 0) && keel_mpmc_chan_try_send(right, 0),
                  "occupy both select send slots");
        }
        keel_cancel_init(&race.cancel, nullptr, 0);
        keel_completion_init(&race.started);
        check(keel_ws_sched_spawn(ws, select_channels, &race) == KEEL_SPAWN_OK, "spawn select");
        check(keel_completion_wait(&race.started, nullptr, after(second)) == KEEL_WAIT_OK, "select starts");
        std::thread competitor([&] {
            if (i % 2 == 0) keel_cancel_trigger(&race.cancel);
            supply_select_resource(right, 2, sending);
        });
        supply_select_resource(left, 1, sending);
        competitor.join();
        check(keel_ws_sched_wait_idle(ws, after(second)), "racing selection drains");
        if (race.status == KEEL_WAIT_OK) {
            check(race.winner < 2 && (sending || race.output == static_cast<int64_t>(race.winner + 1)),
                  "winning arm reports the transferred message");
        } else {
            check(race.output == -1 &&
                  ((race.status == KEEL_SYNC_WAIT_CANCELED && race.winner == 2) ||
                   (race.status == KEEL_SYNC_WAIT_TIMED_OUT && race.winner == 3)),
                  "cancel or deadline wins without touching receive output");
        }
        for (size_t arm = 0; arm < 2; ++arm) {
            int64_t value = -1;
            bool remains = keel_mpmc_chan_try_recv(race.channels[arm], &value);
            bool won = race.status == KEEL_WAIT_OK && race.winner == arm;
            check(remains == (sending ? won : !won), "only the winning arm committed its transfer");
            if (remains) check(value == static_cast<int64_t>(arm + 1), "remaining message is exact");
            check(!keel_mpmc_chan_try_recv(race.channels[arm], nullptr), "no phantom message");
        }
    }
    keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(left);
    keel_mpmc_chan_destroy(right);
}

static void check_abi_select(int64_t sel, int64_t winner, keel_wait_status_t status, const char* message) {
    check(keel_abi_select_wait(sel) == winner && keel_abi_select_status(sel) == status, message);
}

static void test_ordered_select_explicit_deadline() {
    auto* channel = keel_mpmc_chan_create(1);
    check(channel && keel_mpmc_chan_try_send(channel, 41), "prime ordered receive");
    const auto origin = after(0);
    int64_t value = -1;
    size_t winner = 0;
    const keel_select_arm_t arms[]{
        {.kind = KEEL_SELECT_ABI_ORDERED, .as = {.deadline_ns = origin}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {channel, &value}}},
        {.kind = KEEL_SELECT_DEADLINE, .as = {.deadline_ns = origin}},
        {.kind = KEEL_SELECT_CANCEL, .as = {.cancel = nullptr}},
    };
    check(keel_select_wait(arms, 4, nullptr, origin, &winner) == KEEL_SYNC_WAIT_TIMED_OUT &&
              winner == KEEL_SELECT_NO_ARM && value == -1,
          "expired explicit deadline takes precedence over ready ordered arms");
    keel_cancel_state_t canceled;
    keel_cancel_init(&canceled, nullptr, 0);
    keel_cancel_trigger(&canceled);
    check(keel_select_wait(arms, 4, &canceled, origin, &winner) == KEEL_SYNC_WAIT_CANCELED &&
              winner == 2 && value == -1, "cancellation takes precedence over the explicit deadline");
    check(keel_select_wait(arms, 4, nullptr, 0, &winner) == KEEL_WAIT_OK && winner == 0 && value == 41,
          "ordered receive retains its item and takes precedence over a later tick arm");
    keel_mpmc_chan_destroy(channel);
}

static void test_tick_free_expired_scope_cancel() {
    auto* channel = keel_mpmc_chan_create(1);
    check(channel && keel_mpmc_chan_try_send(channel, 41), "prime tick-free scope receive");
    keel_cancel_state_t scope;
    keel_cancel_init(&scope, nullptr, after(-1'000'000));
    auto* frame = keel_current_frame();
    auto* previous_cancel = frame->cancel_state;
    frame->cancel_state = &scope;

    int64_t sel = keel_abi_select_create(2);
    check(sel, "create tick-free ABI select");
    keel_abi_select_set_canceled(sel, 0);
    keel_abi_select_set_recv(sel, 1, reinterpret_cast<intptr_t>(channel));
    check_abi_select(sel, 0, KEEL_SYNC_WAIT_CANCELED,
                     "expired scope deadline wins without a tick arm");
    int64_t value = -1;
    check(keel_mpmc_chan_try_recv(channel, &value) && value == 41,
          "losing tick-free ABI receive leaves its item");
    keel_abi_select_destroy(sel);
    check(keel_mpmc_chan_try_send(channel, 41), "re-prime inline tick-free receive");

    keel_select_arm_t inline_arms[]{
        {.kind = KEEL_SELECT_CANCEL, .as = {.cancel = nullptr}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {channel, nullptr}}},
    };
    value = -1;
    check(keel_abi_select_wait_inline(inline_arms, 2, &value) == 0 && value == -1,
          "inline tick-free select honors an expired scope deadline");
    check(keel_mpmc_chan_try_recv(channel, &value) && value == 41,
          "losing inline tick-free receive leaves its item");
    check(keel_mpmc_chan_try_send(channel, 41), "re-prime flat inline tick-free receive");

    keel_abi_select_arm_t flat_arms[]{
        {KEEL_SELECT_CANCEL, 0, 0},
        {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(channel), 0},
    };
    int64_t status = -1;
    value = -1;
    check(keel_abi_select_wait_inline_ex(flat_arms, 2, &value, &status) == 0 &&
              status == KEEL_SYNC_WAIT_TIMED_OUT && value == -1,
          "flat inline tick-free select honors an expired scope deadline");
    check(keel_mpmc_chan_try_recv(channel, &value) && value == 41,
          "losing flat inline tick-free receive leaves its item");

    frame->cancel_state = previous_cancel;
    keel_mpmc_chan_destroy(channel);
}

static void test_abi_select_pre_ready() {
    keel_cancel_state_t cancel;
    keel_cancel_init(&cancel, nullptr, 0);
    keel_cancel_trigger(&cancel);
    auto* frame = keel_current_frame();
    auto* previous_cancel = frame->cancel_state;
    frame->cancel_state = &cancel;

    enum Arm { recv, send, tick, canceled };
    for (Arm first : {recv, send, tick, canceled}) {
        auto* ready_recv = keel_mpmc_chan_create(1);
        auto* ready_send = keel_mpmc_chan_create(1);
        int64_t sel = keel_abi_select_create(5);
        check(ready_recv && ready_send && sel, "create pre-ready ABI select");
        check(keel_mpmc_chan_try_send(ready_recv, 41), "prime pre-ready ABI receive");
        // Set arms in reverse order so installation order differs from source order.
        for (int i = 3; i >= 0; --i) {
            switch ((first + i) % 4) {
            case recv: keel_abi_select_set_recv(sel, i, reinterpret_cast<intptr_t>(ready_recv)); break;
            case send: keel_abi_select_set_send(sel, i, reinterpret_cast<intptr_t>(ready_send), 42); break;
            case tick: keel_abi_select_set_tick(sel, i, 0); break;
            case canceled: keel_abi_select_set_canceled(sel, i); break;
            }
        }
        keel_abi_select_set_canceled(sel, 4);
        check_abi_select(sel, 0, first == canceled ? KEEL_SYNC_WAIT_CANCELED : KEEL_WAIT_OK,
                         "lowest source ordinal wins among ready recv, send, tick, and canceled arms");
        if (first == recv) check(keel_abi_select_value(sel) == 41, "winning ABI receive returns its value");
        keel_abi_select_destroy(sel);
        int64_t value = 0;
        check(keel_mpmc_chan_try_recv(ready_recv, &value) == (first != recv), "losing ABI recv leaves its item");
        if (first != recv) check(value == 41, "losing ABI recv leaves the original payload");
        check(keel_mpmc_chan_try_recv(ready_send, &value) == (first == send), "losing ABI send enqueues nothing");
        if (first == send) check(value == 42, "winning ABI send enqueues its payload");
        keel_mpmc_chan_destroy(ready_recv);
        keel_mpmc_chan_destroy(ready_send);
    }
    frame->cancel_state = previous_cancel;
}

static void test_abi_select_inline_fast_path() {
    auto* empty = keel_mpmc_chan_create(1);
    auto* ready = keel_mpmc_chan_create(1);
    check(empty && ready && keel_mpmc_chan_try_send(ready, 7), "prime inline ABI select");
    keel_select_arm_t arms[]{
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {empty, nullptr}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {ready, nullptr}}},
    };
    int64_t value = -1;
    check(keel_abi_select_wait_inline(arms, 2, &value) == 1 && value == 7,
          "inline ABI select returns the ready arm and its value");
    check(keel_mpmc_chan_try_send(ready, 7), "re-prime inline ABI select");
    keel_select_arm_t with_tick[]{
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {ready, nullptr}}},
        {.kind = KEEL_SELECT_DEADLINE, .as = {.deadline_ns = 0}},
    };
    check(keel_abi_select_wait_inline(with_tick, 2, &value) == 0 && value == 7,
          "inline ABI select keeps source order when a tick arm is present");
    check(keel_abi_select_wait_inline(nullptr, 2, &value) == -1 &&
              keel_abi_select_wait_inline(arms, 17, &value) == -1,
          "inline ABI select rejects invalid arm counts");
    keel_mpmc_chan_destroy(empty);
    keel_mpmc_chan_destroy(ready);
}

static void test_abi_select_inline_ex_channel_fast_path() {
    auto* empty = keel_mpmc_chan_create(1);
    auto* ready = keel_mpmc_chan_create(1);
    auto* closed = keel_mpmc_chan_create(2);
    check(empty && ready && closed && keel_mpmc_chan_try_send(ready, 7),
          "create channel-only inline-ex select inputs");
    check(keel_mpmc_chan_try_send(closed, 41), "buffer a value before closing");
    keel_mpmc_chan_close(closed);

    keel_abi_select_arm_t arms[]{
        {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(empty), 0},
        {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(ready), 0},
    };
    int64_t value = -1;
    int64_t status = -1;
    check(keel_abi_select_wait_inline_ex(arms, 2, &value, &status) == 1 &&
              status == KEEL_WAIT_OK && value == 7,
          "inline-ex probes channel arms in source order without translation");
    check(keel_mpmc_chan_try_send(ready, 7), "re-prime ordered inline-ex receive");

    keel_abi_select_arm_t drain_and_closed[]{
        {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(closed), 0},
        {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(ready), 0},
    };
    value = -1;
    check(keel_abi_select_wait_inline_ex(drain_and_closed, 2, &value, &status) == 0 &&
              status == KEEL_WAIT_OK && value == 41,
          "a closed channel drains buffered values before reporting closure");
    value = -123;
    check(keel_abi_select_wait_inline_ex(drain_and_closed, 2, &value, &status) == 0 &&
              status == KEEL_SYNC_WAIT_CLOSED && value == -123,
          "closed receives preserve output unless the receive succeeds");

    keel_abi_select_arm_t closed_after_empty[]{
        {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(empty), 0},
        {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(closed), 0},
    };
    check(keel_abi_select_wait_inline_ex(closed_after_empty, 2, &value, &status) == 1 &&
              status == KEEL_SYNC_WAIT_CLOSED,
          "an earlier empty arm does not hide a later closed arm");

    auto* send_closed = keel_mpmc_chan_create(1);
    check(send_closed, "create closed send channel");
    keel_mpmc_chan_close(send_closed);
    keel_abi_select_arm_t send_only[]{
        {KEEL_SELECT_SEND, reinterpret_cast<intptr_t>(send_closed), 9},
    };
    check(keel_abi_select_wait_inline_ex(send_only, 1, &value, &status) == 0 &&
              status == KEEL_SYNC_WAIT_CLOSED,
          "inline-ex reports a closed send without allocating a full select");

    keel_mpmc_chan_destroy(send_closed);
    keel_mpmc_chan_destroy(empty);
    keel_mpmc_chan_destroy(ready);
    keel_mpmc_chan_destroy(closed);
}

static void test_abi_select_closed() {
    int64_t closed = keel_vthread_chan_create(1);
    int64_t blocked = keel_vthread_chan_create(1);
    int64_t sel = keel_abi_select_create(3);
    check(closed && blocked && sel, "create closed-channel ABI select");
    check(keel_vthread_chan_send(closed, INT64_MIN) == KEEL_WAIT_OK, "buffer an item before closing");
    keel_vthread_chan_close(closed);
    keel_abi_select_set_recv(sel, 0, blocked);
    keel_abi_select_set_recv(sel, 1, closed);
    keel_abi_select_set_send(sel, 2, closed, 1);
    check_abi_select(sel, 1, KEEL_WAIT_OK, "ABI recv drains a buffered value after close");
    check(keel_abi_select_value(sel) == INT64_MIN, "ABI preserves the entire signed receive payload");
    check_abi_select(sel, 1, KEEL_SYNC_WAIT_CLOSED, "closed ABI recv returns its ordinal and closed status");
    keel_abi_select_set_recv(sel, 1, blocked);
    check_abi_select(sel, 2, KEEL_SYNC_WAIT_CLOSED, "closed ABI send returns its ordinal and closed status");
    keel_abi_select_destroy(sel);
    keel_vthread_chan_destroy(blocked);
    keel_vthread_chan_destroy(closed);
}

static void test_abi_select_ticks() {
    constexpr int64_t delay = 2'000'000;
    int64_t channel = keel_vthread_chan_create(1);
    int64_t sel = keel_abi_select_create(9);
    check(channel && sel, "create ABI select with heap-backed registrations");
    keel_abi_select_set_recv(sel, 0, channel);
    keel_abi_select_set_canceled(sel, 1);
    for (int i = 2; i < 9; ++i) keel_abi_select_set_tick(sel, i, INT64_MAX);
    keel_abi_select_set_tick(sel, 3, delay * 3);
    keel_abi_select_set_tick(sel, 6, delay);
    keel_abi_select_set_tick(sel, 7, delay);
    std::this_thread::sleep_for(std::chrono::milliseconds(8));
    for (int i = 0; i < 2; ++i) {
        uint64_t start = keel_monotonic_now_ns();
        check_abi_select(sel, 6, KEEL_WAIT_OK, "earliest ABI tick reports the lowest ordinal among equal deadlines");
        check(keel_monotonic_now_ns() - start >= delay, "ABI wait rebases relative ticks at each wait entry");
    }
    keel_abi_select_destroy(sel);
    keel_vthread_chan_destroy(channel);
}

static void test_abi_select_cancellation() {
    enum class Scenario { matched, unmatched, channel_race };
    struct Test {
        int64_t channel;
        Scenario scenario;
        keel_completion_t parked;
        bool received = false;
    };
    auto wait = [](keel_cancel_state_t*, void* arg, int64_t*) {
        auto& test = *static_cast<Test*>(arg);
        int64_t sel = keel_abi_select_create(4);
        check(sel, "create ABI select watching scoped cancellation");
        keel_abi_select_set_recv(sel, 0, test.channel);
        keel_abi_select_set_tick(sel, 1, 5 * second);
        if (test.scenario != Scenario::unmatched) {
            keel_abi_select_set_canceled(sel, 2);
            keel_abi_select_set_canceled(sel, 3);
        } else {
            keel_abi_select_set_recv(sel, 2, test.channel);
            keel_abi_select_set_recv(sel, 3, test.channel);
        }
        keel_carrier_set_switch_observer(announce_park, &test.parked);
        int64_t winner = keel_abi_select_wait(sel);
        keel_carrier_set_switch_observer(nullptr, nullptr);
        if (test.scenario == Scenario::channel_race && winner == 0) {
            check(keel_abi_select_status(sel) == KEEL_WAIT_OK && keel_abi_select_value(sel) == 98,
                  "ABI receive that beats cancellation returns the exact payload");
            test.received = true;
        } else {
            check(winner == (test.scenario == Scenario::unmatched ? -1 : 2) &&
                  keel_abi_select_status(sel) == KEEL_SYNC_WAIT_CANCELED,
                  "scoped cancellation wakes a blocked ABI select and reports the first matching arm");
        }
        keel_abi_select_destroy(sel);
        return 0;
    };

    auto* ws = keel_ws_sched_create(2, 0);
    check(ws, "create ABI cancellation scheduler");
    for (Scenario scenario : {Scenario::matched, Scenario::unmatched, Scenario::channel_race}) {
        Test test{keel_vthread_chan_create(1), scenario, {}};
        keel_completion_init(&test.parked);
        auto* scope = keel_vscope_create_ws(ws, nullptr, 0);
        check(test.channel && scope && keel_vscope_spawn(scope, wait, &test) == KEEL_SPAWN_OK,
              "spawn ABI select in a cancellable scope");
        check(keel_completion_wait(&test.parked, nullptr, after(second)) == KEEL_WAIT_OK,
              "ABI select parks on empty channels before cancellation");
        if (scenario == Scenario::channel_race) {
            std::thread sender([&] {
                check(keel_vthread_chan_send(test.channel, 98) == KEEL_WAIT_OK, "send races ABI cancellation");
            });
            keel_vscope_cancel(scope);
            sender.join();
        } else {
            keel_vscope_cancel(scope);
        }
        check(keel_ws_sched_wait_idle(ws, after(second)), "canceled ABI select exits promptly");
        keel_vscope_destroy(scope);
        int64_t slot = keel_vthread_slot_create();
        check(slot, "create slot to inspect channel after ABI cancellation");
        if (scenario == Scenario::channel_race) {
            check(keel_vthread_chan_try_recv(test.channel, slot) == !test.received,
                  "ABI cancellation and receive commit only the winning arm");
            if (!test.received) check(keel_vthread_slot_value(slot) == 98, "cancel preserves the racing payload");
        }
        check(keel_vthread_chan_send(test.channel, 99) == KEEL_WAIT_OK &&
              keel_vthread_chan_try_recv(test.channel, slot) && keel_vthread_slot_value(slot) == 99,
              "destroyed ABI select leaves no registered receive");
        keel_vthread_slot_destroy(slot);
        keel_vthread_chan_destroy(test.channel);
    }
    keel_ws_sched_destroy(ws);
}

static constexpr int abi_producers = 4;
static constexpr int abi_items = 2'400;

struct AbiSelectStress {
    int64_t channels[2];
    std::array<std::atomic<unsigned>, abi_items> seen{};
    std::atomic<int> producers_left{abi_producers};
};

struct AbiSelectProducer {
    AbiSelectStress& stress;
    int index;
};

static void abi_select_produce(void* arg) {
    auto& producer = *static_cast<AbiSelectProducer*>(arg);
    auto& stress = producer.stress;
    int64_t sel = keel_abi_select_create(3);
    check(sel, "create ABI stress send select");
    keel_abi_select_set_tick(sel, 2, 5 * second);
    for (int i = producer.index; i < abi_items; i += abi_producers) {
        int first = (i / abi_producers + producer.index) % 2;
        keel_abi_select_set_send(sel, 0, stress.channels[first], i);
        keel_abi_select_set_send(sel, 1, stress.channels[1 - first], i);
        int64_t winner = keel_abi_select_wait(sel);
        check((winner == 0 || winner == 1) && keel_abi_select_status(sel) == KEEL_WAIT_OK,
              "ABI stress send commits to one channel");
    }
    keel_abi_select_destroy(sel);
    if (--stress.producers_left == 0) {
        for (int64_t channel : stress.channels) keel_vthread_chan_close(channel);
    }
}

static void abi_select_consume(void* arg) {
    auto& stress = *static_cast<AbiSelectStress*>(arg);
    int64_t sel = keel_abi_select_create(3);
    check(sel, "create ABI stress receive select");
    keel_abi_select_set_recv(sel, 0, stress.channels[0]);
    keel_abi_select_set_recv(sel, 1, stress.channels[1]);
    keel_abi_select_set_tick(sel, 2, 5 * second);
    int open = 2;
    while (open) {
        int64_t winner = keel_abi_select_wait(sel);
        check(winner == 0 || winner == 1, "ABI stress receive progresses before timeout");
        if (keel_abi_select_status(sel) == KEEL_SYNC_WAIT_CLOSED) {
            keel_abi_select_set_canceled(sel, winner);
            --open;
        } else {
            int64_t value = keel_abi_select_value(sel);
            check(keel_abi_select_status(sel) == KEEL_WAIT_OK && value >= 0 && value < abi_items,
                  "ABI stress receive returns a valid payload");
            check(stress.seen[value].fetch_add(1) == 0, "ABI stress rejects a duplicate payload");
        }
    }
    keel_abi_select_destroy(sel);
}

static void test_abi_select_cross_carrier() {
    AbiSelectStress stress{{keel_vthread_chan_create(1), keel_vthread_chan_create(2)}};
    int64_t ws = keel_vthread_isolated_create(4, 0);
    int64_t local = keel_vthread_local_create(0);
    check(ws && local && stress.channels[0] && stress.channels[1], "create ABI stress managers and channels");
    AbiSelectProducer producers[abi_producers]{{stress, 0}, {stress, 1}, {stress, 2}, {stress, 3}};
    for (int i = 0; i < abi_producers; ++i) {
        int64_t manager = i % 2 ? local : ws;
        check(keel_vthread_spawn_native(manager, abi_select_consume, &stress) == KEEL_SPAWN_OK &&
              keel_vthread_spawn_native(manager, abi_select_produce, &producers[i]) == KEEL_SPAWN_OK,
              "spawn ABI select producers and consumers on both managers");
    }
    check(keel_vthread_join(local, after(10 * second)) && keel_vthread_join(ws, after(second)),
          "ABI select stress drains on both managers");
    for (const auto& count : stress.seen) check(count == 1, "ABI select transfers every unique payload once");
    keel_vthread_destroy(local);
    keel_vthread_destroy(ws);
    for (int64_t channel : stress.channels) keel_vthread_chan_destroy(channel);
}

struct ChannelFamilies {
    keel_oneshot_i64_t oneshot;
    keel_watch_i64_t watch;
    keel_broadcast_i64_t broadcast;
    keel_completion_t ready;
    keel_completion_t watch_parked;
    keel_completion_t broadcast_parked;
    keel_completion_t sent;
};

static void receive_channel_families(void* arg) {
    auto& channels = *static_cast<ChannelFamilies*>(arg);
    uint64_t cursor = keel_broadcast_i64_subscribe(&channels.broadcast);
    uint64_t version = 0;
    int64_t value = -1;
    check(keel_watch_i64_changed_wait(&channels.watch, &version, &value, nullptr, after(second)) ==
          KEEL_WAIT_OK && version == 1 && value == 10, "watch initial value");
    keel_completion_signal(&channels.ready);
    check(keel_oneshot_i64_recv_wait(&channels.oneshot, &value, nullptr, after(second)) ==
          KEEL_WAIT_OK && value == 30, "oneshot value crosses carriers");
    check(keel_oneshot_i64_recv_wait(&channels.oneshot, &value, nullptr, 0) ==
          KEEL_SYNC_WAIT_CLOSED && value == 30, "oneshot consumption is terminal");
    keel_carrier_set_switch_observer(announce_park, &channels.watch_parked);
    check(keel_watch_i64_changed_wait(&channels.watch, &version, &value, nullptr, after(second)) ==
          KEEL_WAIT_OK && version == 2 && value == 20, "watch observes new version");
    keel_carrier_set_switch_observer(announce_park, &channels.broadcast_parked);
    check(keel_broadcast_i64_recv_wait(&channels.broadcast, &cursor, &value, nullptr, nullptr, after(second)) ==
          KEEL_WAIT_OK && cursor == 1 && value == -10, "broadcast wakes a parked subscriber");
    keel_carrier_set_switch_observer(nullptr, nullptr);
    check(keel_completion_wait(&channels.sent, nullptr, after(second)) == KEEL_WAIT_OK,
          "broadcast producer finished");
    value = -1;
    uint64_t skipped = 0;
    check(keel_broadcast_i64_recv_wait(&channels.broadcast, &cursor, &value, &skipped, nullptr, after(second)) ==
          KEEL_SYNC_WAIT_LAGGED && cursor == 5 && skipped == 4 && value == -1, "broadcast lag advances cursor only");
    check(keel_broadcast_i64_recv_wait(&channels.broadcast, &cursor, &value, &skipped, nullptr, after(second)) ==
          KEEL_WAIT_OK && cursor == 6 && value == 4, "broadcast resumes at retained value");
    uint64_t independent = 5;
    check(keel_broadcast_i64_try_recv(&channels.broadcast, &independent, &value, nullptr) == KEEL_BCAST_OK &&
          value == 4, "second broadcast subscriber reads independently");
}

static void send_channel_families(void* arg) {
    auto& channels = *static_cast<ChannelFamilies*>(arg);
    check(keel_completion_wait(&channels.ready, nullptr, after(second)) == KEEL_WAIT_OK, "receiver starts");
    check(keel_oneshot_i64_send(&channels.oneshot, 30), "single accepted oneshot send");
    check(!keel_oneshot_i64_send(&channels.oneshot, 31), "second oneshot send rejected");
    check(keel_completion_wait(&channels.watch_parked, nullptr, after(second)) == KEEL_WAIT_OK,
          "watch waiter reaches carrier park before send");
    keel_watch_i64_send(&channels.watch, 20);
    check(keel_completion_wait(&channels.broadcast_parked, nullptr, after(second)) == KEEL_WAIT_OK,
          "broadcast waiter reaches carrier park before send");
    keel_broadcast_i64_send(&channels.broadcast, -10);
    for (int i = 0; i < 20; ++i) keel_broadcast_i64_send(&channels.broadcast, i);
    keel_completion_signal(&channels.sent);
}

static void test_channel_families() {
    auto* ws = keel_ws_sched_create(4, 0);
    check(ws, "create channel family scheduler");
    for (bool raw_receiver : {false, true}) {
        ChannelFamilies channels;
        keel_oneshot_i64_init(&channels.oneshot);
        keel_watch_i64_init(&channels.watch, 10);
        keel_broadcast_i64_init(&channels.broadcast);
        keel_completion_init(&channels.ready);
        keel_completion_init(&channels.watch_parked);
        keel_completion_init(&channels.broadcast_parked);
        keel_completion_init(&channels.sent);
        auto os_task = raw_receiver ? receive_channel_families : send_channel_families;
        auto ws_task = raw_receiver ? send_channel_families : receive_channel_families;
        std::thread thread(os_task, &channels);
        check(keel_ws_sched_spawn(ws, ws_task, &channels) == KEEL_SPAWN_OK, "spawn channel family task");
        check(keel_ws_sched_wait_idle(ws, after(5 * second)), "channel family task drains");
        thread.join();
    }
    keel_ws_sched_destroy(ws);

    keel_oneshot_i64_t oneshot;
    keel_oneshot_i64_init(&oneshot);
    keel_oneshot_i64_close(&oneshot);
    check(!keel_oneshot_i64_send(&oneshot, 15) &&
          keel_oneshot_i64_recv_wait(&oneshot, nullptr, nullptr, 0) == KEEL_SYNC_WAIT_CLOSED,
          "closing an unsent oneshot rejects send and receive");

    keel_watch_i64_t watch;
    keel_watch_i64_init(&watch, 1);
    keel_cancel_state_t token;
    keel_cancel_init(&token, nullptr, 0);
    keel_cancel_trigger(&token);
    uint64_t version = 0;
    int64_t value = -1;
    check(keel_watch_i64_changed_wait(&watch, &version, &value, &token, 0) ==
          KEEL_SYNC_WAIT_CANCELED && version == 0 && value == -1, "canceled watch leaves cursor untouched");
    keel_broadcast_i64_t broadcast;
    keel_broadcast_i64_init(&broadcast);
    uint64_t cursor = 0;
    check(keel_broadcast_i64_recv_wait(&broadcast, &cursor, &value, nullptr, nullptr, after(1'000'000)) ==
          KEEL_SYNC_WAIT_TIMED_OUT && cursor == 0 && value == -1, "empty broadcast times out");
}

struct LockHandoff {
    keel_comutex_t mutex;
    keel_semaphore_t semaphore;
    keel_upgradable_rwlock_t rwlock;
    keel_shutdown_t shutdown;
    std::array<keel_completion_t, 5> parked;
    keel_completion_t writing;
    keel_completion_t release_writer;
};

static void wait_for_lock_handoffs(void* arg) {
    auto& handoff = *static_cast<LockHandoff*>(arg);
    const auto observe = [&](size_t phase) {
        keel_carrier_set_switch_observer(announce_park, &handoff.parked[phase]);
    };
    observe(0);
    check(keel_comutex_lock(&handoff.mutex, nullptr, after(second)) == KEEL_WAIT_OK, "contended CoMutex");
    keel_comutex_unlock(&handoff.mutex);
    observe(1);
    check(keel_semaphore_acquire_wait(&handoff.semaphore, nullptr, after(second)) == KEEL_WAIT_OK,
          "contended semaphore");
    observe(2);
    check(keel_shutdown_wait(&handoff.shutdown, nullptr, after(second)) == KEEL_WAIT_OK, "parked shutdown waiter");
    check(keel_upgradable_rwlock_upgradable_wait(&handoff.rwlock, nullptr, after(second)) == KEEL_WAIT_OK,
          "take upgradable lock beside a reader");
    observe(3);
    check(keel_upgradable_rwlock_upgrade_wait(&handoff.rwlock, nullptr, after(second)) == KEEL_WAIT_OK,
          "upgrade waits for last foreign reader");
    keel_carrier_set_switch_observer(nullptr, nullptr);
    keel_completion_signal(&handoff.writing);
    check(keel_completion_wait(&handoff.release_writer, nullptr, after(second)) == KEEL_WAIT_OK,
          "keep exclusive lock for timeout test");
    keel_upgradable_rwlock_write_unlock(&handoff.rwlock);
    observe(4);
    check(keel_upgradable_rwlock_write_wait(&handoff.rwlock, nullptr, after(second)) == KEEL_WAIT_OK,
          "writer can acquire after a reader unlocks");
    keel_upgradable_rwlock_write_unlock(&handoff.rwlock);
    keel_carrier_set_switch_observer(nullptr, nullptr);
}

static void test_lock_handoffs() {
    LockHandoff handoff;
    keel_comutex_init(&handoff.mutex);
    keel_semaphore_init(&handoff.semaphore, 0);
    keel_upgradable_rwlock_init(&handoff.rwlock);
    keel_shutdown_init(&handoff.shutdown);
    for (auto& parked : handoff.parked) keel_completion_init(&parked);
    keel_completion_init(&handoff.writing);
    keel_completion_init(&handoff.release_writer);
    auto* local = keel_local_sched_create(0);
    check(local, "create lock handoff scheduler");
    check(keel_comutex_try_lock(&handoff.mutex), "hold CoMutex on raw thread");
    check(keel_upgradable_rwlock_try_read(&handoff.rwlock), "hold read lock on raw thread");
    check(keel_local_sched_spawn(local, wait_for_lock_handoffs, &handoff) == KEEL_SPAWN_OK, "spawn lock waiter");

    std::thread remote([&] {
        const auto parked = [&](size_t phase) {
            check(keel_completion_wait(&handoff.parked[phase], nullptr, after(second)) == KEEL_WAIT_OK,
                  "waiter reached carrier park");
        };
        parked(0);
        keel_comutex_unlock(&handoff.mutex);
        parked(1);
        keel_semaphore_release(&handoff.semaphore);
        parked(2);
        keel_shutdown_trigger(&handoff.shutdown);
        parked(3);
        check(!keel_upgradable_rwlock_try_read(&handoff.rwlock), "queued upgrade blocks new readers");
        keel_upgradable_rwlock_read_unlock(&handoff.rwlock);
        check(keel_completion_wait(&handoff.writing, nullptr, after(second)) == KEEL_WAIT_OK, "upgrade completed");
        check(keel_upgradable_rwlock_read_wait(&handoff.rwlock, nullptr, after(2'000'000)) ==
              KEEL_SYNC_WAIT_TIMED_OUT, "raw reader times out behind virtual writer");
        keel_cancel_state_t canceled;
        keel_cancel_init(&canceled, nullptr, 0);
        keel_cancel_trigger(&canceled);
        check(keel_upgradable_rwlock_write_wait(&handoff.rwlock, &canceled, 0) ==
              KEEL_SYNC_WAIT_CANCELED, "canceled writer does not acquire");
        keel_completion_signal(&handoff.release_writer);
        // The local writer may reacquire immediately. Either order must drain.
        check(keel_upgradable_rwlock_read_wait(&handoff.rwlock, nullptr, after(second)) == KEEL_WAIT_OK,
              "reader eventually acquires after writer");
        keel_upgradable_rwlock_read_unlock(&handoff.rwlock);
    });
    check(keel_local_sched_wait_idle(local, after(5 * second)), "local lock handoffs drain");
    remote.join();
    check(!keel_semaphore_try_acquire(&handoff.semaphore), "exactly one permit was transferred");
    keel_cancel_state_t canceled;
    keel_cancel_init(&canceled, nullptr, 0);
    keel_cancel_trigger(&canceled);
    keel_semaphore_release(&handoff.semaphore);
    check(keel_semaphore_acquire_wait(&handoff.semaphore, &canceled, 0) == KEEL_SYNC_WAIT_CANCELED &&
          keel_semaphore_try_acquire(&handoff.semaphore), "canceled acquire preserves permit");
    check(keel_upgradable_rwlock_try_read(&handoff.rwlock) &&
          keel_upgradable_rwlock_try_upgradable(&handoff.rwlock), "hold reader and upgrader");
    check(keel_upgradable_rwlock_upgrade_wait(&handoff.rwlock, nullptr, after(1'000'000)) ==
          KEEL_SYNC_WAIT_TIMED_OUT, "upgrade can time out");
    check(!keel_upgradable_rwlock_try_upgradable(&handoff.rwlock), "timed out upgrade retains its lock");
    keel_upgradable_rwlock_upgradable_unlock(&handoff.rwlock);
    keel_upgradable_rwlock_read_unlock(&handoff.rwlock);
    keel_local_sched_destroy(local);
}

struct MutexCounter {
    keel_comutex_t mutex;
    int count = 0;
};

static void increment_under_mutex(void* arg) {
    auto& counter = *static_cast<MutexCounter*>(arg);
    for (int i = 0; i < 500; ++i) {
        check(keel_comutex_lock(&counter.mutex, nullptr, after(5 * second)) == KEEL_WAIT_OK, "lock counter");
        ++counter.count;
        keel_comutex_unlock(&counter.mutex);
    }
}

static void test_comutex_contention() {
    auto* ws = keel_ws_sched_create(4, 0);
    check(ws, "create mutex scheduler");
    MutexCounter counter;
    keel_comutex_init(&counter.mutex);
    std::thread first(increment_under_mutex, &counter);
    std::thread second_thread(increment_under_mutex, &counter);
    for (int i = 0; i < 4; ++i) {
        check(keel_ws_sched_spawn(ws, increment_under_mutex, &counter) == KEEL_SPAWN_OK, "spawn counter");
    }
    first.join();
    second_thread.join();
    check(keel_ws_sched_wait_idle(ws, after(5 * second)) && counter.count == 3000,
          "CoMutex protects raw and virtual participants");
    keel_ws_sched_destroy(ws);
}

struct OnceRetry {
    keel_once_t once;
    keel_completion_t started;
    keel_completion_t parked;
    std::atomic<int> calls{0};
    int published = 0;
};

static bool initialize_once(void* arg) {
    auto& retry = *static_cast<OnceRetry*>(arg);
    if (++retry.calls == 1) {
        keel_completion_signal(&retry.started);
        check(keel_completion_wait(&retry.parked, nullptr, after(second)) == KEEL_WAIT_OK,
              "Once caller parks during first initialization");
        return false;
    }
    retry.published = 42;
    return true;
}

static void retry_once(void* arg) {
    auto& retry = *static_cast<OnceRetry*>(arg);
    check(keel_completion_wait(&retry.started, nullptr, after(second)) == KEEL_WAIT_OK, "Once leader starts");
    keel_carrier_set_switch_observer(announce_park, &retry.parked);
    check(keel_once_call(&retry.once, initialize_once, &retry, nullptr, after(second)) == KEEL_WAIT_OK &&
          retry.published == 42, "parked Once caller retries failed initializer");
    keel_carrier_set_switch_observer(nullptr, nullptr);
}

static void test_once_retry() {
    OnceRetry retry;
    keel_once_init(&retry.once);
    keel_completion_init(&retry.started);
    keel_completion_init(&retry.parked);
    auto* local = keel_local_sched_create(0);
    check(local, "create Once scheduler");
    std::thread leader([&] {
        check(keel_once_call(&retry.once, initialize_once, &retry, nullptr, after(second)) ==
              KEEL_SYNC_WAIT_INIT_FAILED, "Once reports initializer failure");
    });
    check(keel_local_sched_spawn(local, retry_once, &retry) == KEEL_SPAWN_OK, "spawn Once retry");
    check(keel_local_sched_wait_idle(local, after(5 * second)), "Once retry drains");
    leader.join();
    check(keel_once_call(&retry.once, initialize_once, &retry, nullptr, 0) == KEEL_WAIT_OK &&
          retry.calls == 2 && retry.published == 42, "Once retains one successful result");
    keel_local_sched_destroy(local);
}

struct FlightTest {
    keel_singleflight_t flight;
    keel_once_map_t* map;
    bool legacy_follower = false;
    keel_completion_t started;
    keel_completion_t parked;
    std::atomic<int> calls{0};
};

static int64_t load_flight(int64_t key, void* arg) {
    auto& test = *static_cast<FlightTest*>(arg);
    if (++test.calls == 1) {
        keel_completion_signal(&test.started);
        check(keel_completion_wait(&test.parked, nullptr, after(second)) == KEEL_WAIT_OK,
              "overlapping follower parks before the leader publishes");
    }
    return key * 100;
}

static void run_flight(FlightTest& test, bool follower) {
    int64_t value = -1;
    bool shared = false;
    if (follower && test.legacy_follower) {
        check(keel_singleflight_do(&test.flight, 7, load_flight, &test, &shared) == 700 && shared,
              "legacy lookup joins a modern in-flight loader");
        return;
    }
    auto status = test.map
        ? keel_once_map_get_wait(test.map, 7, load_flight, &test, &value, nullptr, after(second))
        : keel_singleflight_do_wait(&test.flight, 7, load_flight, &test, &value, &shared, nullptr, after(second));
    check(status == KEEL_WAIT_OK && value == 700, "coalesced key returns the leader's value");
    if (!test.map) check(shared == follower, "SingleFlight distinguishes leader and follower");
}

static void join_flight(void* arg) {
    auto& test = *static_cast<FlightTest*>(arg);
    check(keel_completion_wait(&test.started, nullptr, after(second)) == KEEL_WAIT_OK, "flight leader starts");
    keel_carrier_set_switch_observer(announce_park, &test.parked);
    run_flight(test, true);
    keel_carrier_set_switch_observer(nullptr, nullptr);
}

static void test_singleflight_and_once_map() {
    auto* ws = keel_ws_sched_create(4, 0);
    check(ws, "create keyed-coalescing scheduler");
    for (int mode = 0; mode < 3; ++mode) {
        FlightTest test;
        bool cached = mode == 1;
        test.map = cached ? keel_once_map_create() : nullptr;
        test.legacy_follower = mode == 2;
        check(!cached || test.map, "create OnceMap");
        keel_singleflight_init(&test.flight);
        keel_completion_init(&test.started);
        keel_completion_init(&test.parked);
        std::thread leader(run_flight, std::ref(test), false);
        check(keel_ws_sched_spawn(ws, join_flight, &test) == KEEL_SPAWN_OK, "spawn flight follower");
        leader.join();
        check(keel_ws_sched_wait_idle(ws, after(5 * second)), "flight follower drains");
        check(test.calls == 1, "same key executes once while callers overlap");
        if (test.legacy_follower) {
            bool shared = false;
            check(keel_singleflight_do(&test.flight, 7, load_flight, &test, &shared) == 700 &&
                  shared && test.calls == 1, "legacy lookup retains shared result");
        }
        run_flight(test, false);
        check(test.calls == (cached ? 1 : 2), "OnceMap retains results and SingleFlight reexecutes");
        if (cached) {
            keel_cancel_state_t token;
            keel_cancel_init(&token, nullptr, 0);
            keel_cancel_trigger(&token);
            int64_t value = -1;
            check(keel_once_map_get_wait(test.map, 8, load_flight, &test, &value, &token, 0) ==
                  KEEL_SYNC_WAIT_CANCELED && value == -1 && test.calls == 1,
                  "canceled OnceMap lookup leaves the key uninitialized");
            check(keel_once_map_get_wait(test.map, 8, load_flight, &test, &value, nullptr, 0) ==
                  KEEL_WAIT_OK && value == 800 && test.calls == 2, "lookup can initialize canceled key");
        }
        keel_once_map_destroy(test.map);
    }
    keel_ws_sched_destroy(ws);
}

struct ScopeTest {
    keel_ws_sched_t* ws = nullptr;
    keel_local_sched_t* local = nullptr;
    keel_mpmc_chan_t* channel = nullptr;
    keel_cancel_state_t root;
    keel_completion_t parent_parked;
    keel_completion_t leaf_parked;
    keel_completion_t leaf_canceled;
    keel_completion_t allow_exit;
    std::atomic<bool> leaf_exited{false};
    std::atomic<bool> joined{false};
};

static keel_vscope_t* make_scope(ScopeTest& test, keel_cancel_state_t* parent, int64_t deadline) {
    return test.local ? keel_vscope_create_local(test.local, parent, deadline)
                      : keel_vscope_create_ws(test.ws, parent, deadline);
}

static int nested_scope_leaf(keel_cancel_state_t* cancel, void* arg, int64_t*) {
    auto& test = *static_cast<ScopeTest*>(arg);
    check(cancel == keel_cancel_current() && cancel->deadline_ns == test.root.deadline_ns,
          "scope carrier carries the child token and inherited deadline");
    keel_carrier_set_switch_observer(announce_park, &test.leaf_parked);
    int64_t out = -1;
    auto status = keel_mpmc_chan_recv_wait(test.channel, &out, cancel, 0);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    check(status == KEEL_SYNC_WAIT_CANCELED && out == -1, "fail-fast cancels nested parked receive");
    keel_completion_signal(&test.leaf_canceled);
    check(keel_completion_wait(&test.allow_exit, nullptr, after(5 * second)) == KEEL_WAIT_OK,
          "scope waits for canceled child's cleanup");
    test.leaf_exited = true;
    return -1;
}

static int nested_scope(keel_cancel_state_t* cancel, void* arg, int64_t*) {
    auto& test = *static_cast<ScopeTest*>(arg);
    check(cancel == keel_cancel_current(), "scope callback gets its bound token");
    auto* nested = make_scope(test, nullptr, 0);
    check(nested && keel_vscope_spawn(nested, nested_scope_leaf, &test) == KEEL_SPAWN_OK,
          "nested scope inherits cancellation from the running task");
    check(keel_vscope_join(nested) == -1, "nested join drains after parent cancellation");
    keel_vscope_destroy(nested);
    return -1;
}

static int fail_scope_child(keel_cancel_state_t*, void* arg, int64_t*) {
    auto& test = *static_cast<ScopeTest*>(arg);
    check(keel_completion_wait(&test.leaf_parked, nullptr, after(5 * second)) == KEEL_WAIT_OK,
          "sibling reaches channel park before failure");
    check(keel_completion_wait(&test.parent_parked, nullptr, after(5 * second)) == KEEL_WAIT_OK,
          "parent reaches scope join park before failure");
    return 503;
}

static void join_scope_children(void* arg) {
    auto& test = *static_cast<ScopeTest*>(arg);
    auto* scope = make_scope(test, &test.root, 0);
    check(scope, "create task scope");
    check(keel_vscope_spawn(scope, nested_scope, &test) == KEEL_SPAWN_OK, "spawn nested scope");
    check(keel_vscope_spawn(scope, fail_scope_child, &test) == KEEL_SPAWN_OK, "spawn failing child");
    keel_carrier_set_switch_observer(announce_park, &test.parent_parked);
    check(keel_vscope_join(scope) == 503, "parent joins whole scope and returns first child error");
    keel_carrier_set_switch_observer(nullptr, nullptr);
    check(test.leaf_exited, "parent sees child cleanup before join returns");
    check(!keel_cancel_is_canceled(&test.root), "fail-fast keeps parent token active");
    check(keel_vscope_spawn(scope, fail_scope_child, &test) == KEEL_SPAWN_SHUTTING_DOWN,
          "joined scope rejects new children");
    keel_vscope_destroy(scope);
    test.joined = true;
}

static void test_structured_scopes() {
    for (bool pinned : {true, false}) {
        ScopeTest test;
        if (pinned) test.local = keel_local_sched_create(0);
        else test.ws = keel_ws_sched_create(4, 0);
        check(test.local || test.ws, "create scope scheduler");
        test.channel = keel_mpmc_chan_create(1);
        check(test.channel, "create parked child channel");
        keel_cancel_init(&test.root, nullptr, after(30 * second));
        keel_completion_init(&test.parent_parked);
        keel_completion_init(&test.leaf_parked);
        keel_completion_init(&test.leaf_canceled);
        keel_completion_init(&test.allow_exit);

        auto spawned = pinned ? keel_local_sched_spawn(test.local, join_scope_children, &test)
                              : keel_ws_sched_spawn(test.ws, join_scope_children, &test);
        check(spawned == KEEL_SPAWN_OK, "spawn the joining parent");
        std::thread release([&] {
            check(keel_completion_wait(&test.leaf_canceled, nullptr, after(5 * second)) == KEEL_WAIT_OK,
                  "fail-fast wakes a parked nested child before its 30-second deadline");
            check(!test.joined, "parent is still joining during canceled child cleanup");
            keel_completion_signal(&test.allow_exit);
        });
        bool idle = pinned ? keel_local_sched_wait_idle(test.local, after(10 * second))
                           : keel_ws_sched_wait_idle(test.ws, after(10 * second));
        check(idle && test.joined, "parent and all scoped children terminate");
        release.join();
        auto stats = pinned ? keel_local_sched_stats(test.local) : keel_ws_sched_stats(test.ws);
        check(stats.spawned_total == 4 && stats.completed_total == 4 && stats.active_tasks == 0,
              "each scoped task exits exactly once");
        keel_local_sched_destroy(test.local);
        keel_ws_sched_destroy(test.ws);
        keel_mpmc_chan_destroy(test.channel);
    }
}

static int increment_scope_child(keel_cancel_state_t*, void* arg, int64_t*) {
    ++*static_cast<std::atomic<int>*>(arg);
    return 0;
}

static void test_scope_deadlines() {
    auto* local = keel_local_sched_create(0);
    check(local, "create deadline test LocalTaskMgr");
    keel_cancel_state_t parent;
    keel_cancel_init(&parent, nullptr, 1);
    std::atomic<int> calls{0};
    keel_task_scope_group_t legacy;
    keel_task_scope_group_init(&legacy, &parent, 0);
    check(keel_task_scope_spawn(&legacy, increment_scope_child, &calls) == -1 &&
              legacy.task_count == 0, "legacy scope rejects an expired inherited deadline");
    auto* expired = keel_vscope_create_local(local, &parent, 0);
    check(expired && keel_vscope_spawn(expired, increment_scope_child, &calls) ==
              KEEL_SPAWN_SHUTTING_DOWN && keel_vscope_join(expired) == -1 && calls == 0,
          "expired virtual scope rejects admission and joins canceled");
    keel_vscope_destroy(expired);

    struct {
        keel_local_sched_t* local;
        keel_completion_t canceled;
        bool cleaned = false;
        bool joined = false;
    } test{.local = local, .canceled = {}};
    keel_completion_init(&test.canceled);
    auto joiner = [](void* arg) {
        auto& state = *static_cast<decltype(test)*>(arg);
        auto* scope = keel_vscope_create_local(state.local, nullptr, after(second / 5));
        auto child = [](keel_cancel_state_t* cancel, void* ctx, int64_t*) {
            auto& child_state = *static_cast<decltype(test)*>(ctx);
            auto notify = [](void* completion) {
                keel_completion_signal(static_cast<keel_completion_t*>(completion));
            };
            auto* sub = keel_cancel_subscribe(cancel, notify, &child_state.canceled);
            check(sub && keel_completion_wait(&child_state.canceled, nullptr, 0) == KEEL_WAIT_OK &&
                      keel_cancel_is_canceled(cancel), "join deadline cancels the parked child");
            keel_cancel_unsubscribe(sub);
            keel_coro_yield();
            check(!child_state.joined, "join stays parked while canceled child cleans up");
            child_state.cleaned = true;
            return 0;
        };
        check(scope && keel_vscope_spawn(scope, child, arg) == KEEL_SPAWN_OK, "spawn deadline child");
        check(keel_vscope_join(scope) == -1 && state.cleaned, "timed join drains child cleanup");
        state.joined = true;
        keel_vscope_destroy(scope);
    };
    check(keel_local_sched_spawn(local, joiner, &test) == KEEL_SPAWN_OK &&
              keel_local_sched_wait_idle(local, after(5 * second)) && test.joined,
          "scope deadline test drains on a single carrier");
    keel_local_sched_destroy(local);
}

static void test_scope_exit_races() {
    auto* ws = keel_ws_sched_create(4, 0);
    check(ws, "create scope exit race scheduler");
    std::atomic<int> finished{0};
    for (int round = 0; round < 250; ++round) {
        auto* scope = keel_vscope_create_ws(ws, nullptr, 0);
        check(scope && keel_vscope_spawn(scope, increment_scope_child, &finished) == KEEL_SPAWN_OK,
              "spawn a short-lived scope child");
        check(keel_vscope_join(scope) == 0 && finished == round + 1, "last child and join registration race");
        keel_vscope_destroy(scope);
    }
    check(keel_ws_sched_wait_idle(ws, after(5 * second)), "short-lived scope children drain");
    keel_ws_sched_destroy(ws);
}

struct SupervisorTest {
    keel_ws_sched_t* ws = nullptr;
    keel_local_sched_t* local = nullptr;
    keel_vsupervisor_t* supervisor = nullptr;
    keel_completion_t background_parked;
    keel_completion_t background_canceled;
    keel_completion_t drain_parked;
    keel_completion_t release_background;
    keel_shutdown_t never_triggered;
    std::atomic<bool> background_exited{false};
    std::atomic<bool> drained{false};
};

static int supervised_background(keel_cancel_state_t* cancel, void* arg, int64_t*) {
    auto& test = *static_cast<SupervisorTest*>(arg);
    check(keel_cancel_current() == cancel && !cancel->parent && !keel_cancel_is_canceled(cancel),
          "adopted work has its own supervisor token");
    keel_carrier_set_switch_observer(announce_park, &test.background_parked);
    check(keel_shutdown_wait(&test.never_triggered, cancel, after(30 * second)) == KEEL_SYNC_WAIT_CANCELED,
          "supervisor shutdown wakes adopted work");
    keel_carrier_set_switch_observer(nullptr, nullptr);
    keel_completion_signal(&test.background_canceled);
    check(keel_completion_wait(&test.release_background, nullptr, after(5 * second)) == KEEL_WAIT_OK,
          "adopted work can run shutdown cleanup");
    test.background_exited = true;
    return -1;
}

static int adopt_from_scope(keel_cancel_state_t*, void* arg, int64_t*) {
    auto& test = *static_cast<SupervisorTest*>(arg);
    check(keel_vsupervisor_adopt(test.supervisor, supervised_background, &test) == KEEL_SPAWN_OK,
          "adopt background work from a scope");
    return 0;
}

static void supervise_background(void* arg) {
    auto& test = *static_cast<SupervisorTest*>(arg);
    test.supervisor = test.local ? keel_vsupervisor_create_local(test.local, 1)
                                 : keel_vsupervisor_create_ws(test.ws, 1);
    check(test.supervisor, "create bounded supervisor");
    auto* scope = test.local ? keel_vscope_create_local(test.local, nullptr, 0)
                             : keel_vscope_create_ws(test.ws, nullptr, 0);
    check(scope && keel_vscope_spawn(scope, adopt_from_scope, &test) == KEEL_SPAWN_OK,
          "spawn task that adopts background work");
    check(keel_vscope_join(scope) == 0, "scope joins while detached work remains live");
    keel_vscope_destroy(scope);
    check(keel_completion_wait(&test.background_parked, nullptr, after(5 * second)) == KEEL_WAIT_OK &&
          !keel_completion_is_done(&test.background_canceled), "adopted task outlives its submitting scope");
    check(keel_vsupervisor_adopt(test.supervisor, supervised_background, &test) == KEEL_SPAWN_OVERLOADED,
          "supervisor counts parked work against backpressure");

    keel_carrier_set_switch_observer(announce_park, &test.drain_parked);
    keel_vsupervisor_drain(test.supervisor);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    check(test.background_exited, "supervisor drain waits for adopted work to finish cleanup");
    check(keel_vsupervisor_adopt(test.supervisor, supervised_background, &test) == KEEL_SPAWN_SHUTTING_DOWN,
          "supervisor rejects adoption after shutdown");
    keel_vsupervisor_destroy(test.supervisor);
    test.drained = true;
}

static void test_supervisor_drain() {
    for (bool pinned : {true, false}) {
        SupervisorTest test;
        if (pinned) test.local = keel_local_sched_create(0);
        else test.ws = keel_ws_sched_create(4, 0);
        check(test.local || test.ws, "create supervisor scheduler");
        keel_completion_init(&test.background_parked);
        keel_completion_init(&test.background_canceled);
        keel_completion_init(&test.drain_parked);
        keel_completion_init(&test.release_background);
        keel_shutdown_init(&test.never_triggered);
        auto spawned = pinned ? keel_local_sched_spawn(test.local, supervise_background, &test)
                              : keel_ws_sched_spawn(test.ws, supervise_background, &test);
        check(spawned == KEEL_SPAWN_OK, "spawn supervisor owner");

        std::thread release([&] {
            check(keel_completion_wait(&test.background_canceled, nullptr, after(5 * second)) == KEEL_WAIT_OK,
                  "remote observer sees detached cancellation");
            check(keel_completion_wait(&test.drain_parked, nullptr, after(5 * second)) == KEEL_WAIT_OK,
                  "supervisor drain parks until cleanup");
            check(!test.drained, "supervisor remains parked during cleanup");
            keel_completion_signal(&test.release_background);
        });
        bool idle = pinned ? keel_local_sched_wait_idle(test.local, after(10 * second))
                           : keel_ws_sched_wait_idle(test.ws, after(10 * second));
        check(idle && test.drained, "detached work drains on either scheduler");
        release.join();
        auto stats = pinned ? keel_local_sched_stats(test.local) : keel_ws_sched_stats(test.ws);
        check(stats.spawned_total == 3 && stats.completed_total == 3 && stats.active_tasks == 0,
              "supervisor completes all owned and parent tasks");
        keel_local_sched_destroy(test.local);
        keel_ws_sched_destroy(test.ws);
    }
}

static void test_mpmc_wait_op_arm() {
    auto* buffered = keel_mpmc_chan_create(1);
    check(buffered != nullptr, "create buffered arm channel");
    check(keel_mpmc_chan_try_send(buffered, 11), "seed buffered arm channel");
    keel_wait_op_t op;
    check(keel_wait_op_init(&op), "arm wait op");
    keel_carrier_wait_node_t node{};
    int64_t value = -1;
    keel_wait_status_t status = KEEL_SYNC_WAIT_CLOSED;
    check(keel_mpmc_chan_wait_op_arm_recv(buffered, &op, &node, &value, &status) &&
              status == KEEL_WAIT_OK && value == 11,
          "buffered arm recv did not complete immediately");
    check(keel_mpmc_chan_wait_op_arm_send(buffered, 12, &op, &node, &status) &&
              status == KEEL_WAIT_OK,
          "buffered arm send did not complete immediately");
    check(keel_mpmc_chan_try_recv(buffered, &value) && value == 12,
          "buffered arm send published the wrong value");
    keel_wait_op_destroy(&op);
    keel_mpmc_chan_destroy(buffered);

    auto* channel = keel_mpmc_chan_create(0);
    check(channel != nullptr, "create unbuffered arm channel");
    check(keel_wait_op_init(&op), "arm wait op for rendezvous");
    keel_carrier_wait_node_t rendezvous{};
    value = 0;
    check(!keel_mpmc_chan_wait_op_arm_recv(channel, &op, &rendezvous, &value, &status) &&
              status == KEEL_WAIT_PENDING,
          "unbuffered arm recv did not park on the waiter queue");
    std::thread sender([&] {
        check(keel_mpmc_chan_send_wait(channel, 42, nullptr, after(5 * second)) == KEEL_WAIT_OK,
              "rendezvous send failed");
    });
    check(keel_wait_op_park(&op, static_cast<uint64_t>(after(5 * second))) == KEEL_WAIT_COMPLETED &&
              value == 42,
          "armed recv did not receive the rendezvous value");
    keel_mpmc_chan_wait_op_cancel_recv(channel, &op, &rendezvous);
    sender.join();
    keel_wait_op_destroy(&op);

    check(keel_wait_op_init(&op), "arm wait op for cancel");
    keel_carrier_wait_node_t cancelled{};
    value = 0;
    check(!keel_mpmc_chan_wait_op_arm_recv(channel, &op, &cancelled, &value, &status),
          "cancel arm unexpectedly completed");
    keel_mpmc_chan_wait_op_cancel_recv(channel, &op, &cancelled);
    check(keel_wait_op_park(&op, static_cast<uint64_t>(after(second))) == KEEL_WAIT_CANCELED,
          "cancel arm did not retire the wait operation");
    keel_wait_op_destroy(&op);

    check(keel_wait_op_init(&op), "arm wait op for send rendezvous");
    keel_carrier_wait_node_t send_node{};
    check(!keel_mpmc_chan_wait_op_arm_send(channel, 77, &op, &send_node, &status),
          "send arm unexpectedly completed");
    std::thread receiver([&] {
        int64_t received = 0;
        check(keel_mpmc_chan_recv_wait(channel, &received, nullptr, after(5 * second)) == KEEL_WAIT_OK &&
                  received == 77,
              "send arm rendezvous value was wrong");
    });
    check(keel_wait_op_park(&op, static_cast<uint64_t>(after(5 * second))) == KEEL_WAIT_COMPLETED,
          "send arm did not complete");
    keel_mpmc_chan_wait_op_cancel_send(channel, &op, &send_node);
    receiver.join();
    keel_wait_op_destroy(&op);
    keel_mpmc_chan_destroy(channel);
}

static void test_buffered_direct_handoff_fifo() {
    auto* channel = keel_mpmc_chan_create(4);
    check(channel, "create direct-handoff channel");

    struct Receiver {
        keel_mpmc_chan_t* channel;
        keel_completion_t parked;
        int64_t value = -1;
        keel_wait_status_t status = 0;
    };
    auto receive = [](void* arg) {
        auto& receiver = *static_cast<Receiver*>(arg);
        keel_carrier_set_switch_observer(announce_park, &receiver.parked);
        receiver.status = keel_mpmc_chan_recv_wait(receiver.channel, &receiver.value, nullptr,
                                                   after(5 * second));
        keel_carrier_set_switch_observer(nullptr, nullptr);
    };

    Receiver first{channel, {}, -1, 0};
    Receiver second_receiver{channel, {}, -1, 0};
    keel_completion_init(&first.parked);
    keel_completion_init(&second_receiver.parked);
    std::thread first_thread(receive, &first);
    check(keel_completion_wait(&first.parked, nullptr, after(second)) == KEEL_WAIT_OK,
          "first receiver parks on an empty buffered channel");
    std::thread second_thread(receive, &second_receiver);
    check(keel_completion_wait(&second_receiver.parked, nullptr, after(second)) == KEEL_WAIT_OK,
          "second receiver parks in FIFO order");
    check(keel_mpmc_chan_try_send(channel, 10), "direct-handoff send succeeds");
    check(keel_mpmc_chan_try_send(channel, 20), "second direct-handoff send succeeds");
    first_thread.join();
    second_thread.join();
    check(first.status == KEEL_WAIT_OK && first.value == 10 &&
              second_receiver.status == KEEL_WAIT_OK && second_receiver.value == 20,
          "parked receivers receive directly handed-off values in FIFO order");

    keel_wait_op_t canceled_op;
    keel_wait_status_t status = KEEL_SYNC_WAIT_CLOSED;
    check(keel_wait_op_init(&canceled_op), "initialize canceled receiver");
    keel_carrier_wait_node_t canceled_node{};
    int64_t canceled_value = -1;
    check(!keel_mpmc_chan_wait_op_arm_recv(channel, &canceled_op, &canceled_node, &canceled_value,
                                           &status),
          "canceled receiver is still queued");
    check(keel_wait_op_try_complete(&canceled_op, KEEL_WAIT_CANCELED, KEEL_WAIT_NO_ARM, 0),
          "cancel the queued receiver");

    check(keel_mpmc_chan_try_send(channel, 30) && keel_mpmc_chan_try_send(channel, 31),
          "a canceled waiter cannot consume; both values enter the ring");
    check(canceled_node.done.load(std::memory_order_acquire) == 1,
          "an unlinked canceled arm publishes its done marker");
    int64_t value = -1;
    check(keel_mpmc_chan_try_recv(channel, &value) && value == 30 &&
              keel_mpmc_chan_try_recv(channel, &value) && value == 31,
          "ring values retain FIFO order before any later direct handoff");
    keel_mpmc_chan_wait_op_cancel_recv(channel, &canceled_op, &canceled_node);
    keel_wait_op_destroy(&canceled_op);

    keel_wait_op_t third;
    check(keel_wait_op_init(&third), "initialize empty-ring receiver");
    keel_carrier_wait_node_t third_node{};
    int64_t third_value = -1;
    check(!keel_mpmc_chan_wait_op_arm_recv(channel, &third, &third_node, &third_value, &status),
          "receiver parks again on the drained ring");
    check(keel_mpmc_chan_try_send(channel, 40), "empty-ring send completes directly");
    check(keel_wait_op_park(&third, static_cast<uint64_t>(after(second))) == KEEL_WAIT_COMPLETED &&
              third_value == 40,
          "an empty ring delivers directly without a stale ring item");
    check(third_node.done.load(std::memory_order_acquire) == 1,
          "a direct-handoff winner publishes its done marker");

    keel_mpmc_chan_wait_op_cancel_recv(channel, &third, &third_node);
    keel_wait_op_destroy(&third);
    keel_mpmc_chan_destroy(channel);
}

static void test_abi_select_channel_hammer() {
    constexpr int producers = 2;
    constexpr int consumers = 2;
    constexpr int per_worker = 50'000;
    constexpr int items = producers * per_worker;
    struct Hammer {
        keel_mpmc_chan_t* channels[2];
        std::array<std::atomic<unsigned>, items> seen{};
        std::atomic<int> received{0};
        std::atomic<int64_t> checksum{0};
        int64_t deadline = after(30 * second);
    } hammer{};
    hammer.channels[0] = keel_mpmc_chan_create(64);
    hammer.channels[1] = keel_mpmc_chan_create(64);
    check(hammer.channels[0] && hammer.channels[1], "create select hammer channels");

    std::vector<std::thread> workers;
    for (int producer = 0; producer < producers; ++producer) {
        workers.emplace_back([&, producer] {
            for (int i = 0; i < per_worker; ++i) {
                const int64_t value = int64_t{producer} * per_worker + i;
                keel_abi_select_arm_t arms[]{
                    {KEEL_SELECT_SEND,
                     reinterpret_cast<intptr_t>(hammer.channels[i & 1]), value},
                    {KEEL_SELECT_SEND,
                     reinterpret_cast<intptr_t>(hammer.channels[(i + 1) & 1]), value},
                };
                int64_t status = 0;
                check(keel_abi_select_wait_inline_ex(arms, 2, nullptr, &status) >= 0 &&
                          status == KEEL_WAIT_OK,
                      "select hammer send completes");
            }
        });
    }
    for (int consumer = 0; consumer < consumers; ++consumer) {
        workers.emplace_back([&] {
            for (int i = 0; i < per_worker; ++i) {
                keel_abi_select_arm_t arms[]{
                    {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(hammer.channels[0]), 0},
                    {KEEL_SELECT_RECV, reinterpret_cast<intptr_t>(hammer.channels[1]), 0},
                };
                int64_t value = -1;
                int64_t status = 0;
                check(keel_abi_select_wait_inline_ex(arms, 2, &value, &status) >= 0 &&
                          status == KEEL_WAIT_OK && value >= 0 && value < items,
                      "select hammer receive completes");
                check(hammer.seen[value].fetch_add(1) == 0, "select hammer receives unique values");
                ++hammer.received;
                hammer.checksum += value;
            }
        });
    }
    for (auto& worker : workers) worker.join();
    check(hammer.received == items &&
              hammer.checksum == int64_t{items} * (items - 1) / 2,
          "select hammer transfers every item exactly once");
    for (const auto& count : hammer.seen) {
        check(count.load() == 1, "select hammer has no duplicate or missing values");
    }
    for (auto* channel : hammer.channels) keel_mpmc_chan_destroy(channel);
}

static void test_wait_gate_contention() {
    keel_wait_gate_t gate;
    keel_wait_gate_init(&gate);
    check(keel_wait_gate_trylock(&gate), "an idle wait gate is immediately available");
    check(!keel_wait_gate_trylock(&gate), "a held wait gate rejects a second owner");
    keel_wait_gate_unlock(&gate);

    std::atomic<int> owned{0};
    std::atomic<bool> overlap{false};
    std::vector<std::thread> workers;
    for (int i = 0; i < 8; ++i) {
        workers.emplace_back([&] {
            for (int j = 0; j < 20'000; ++j) {
                keel_wait_gate_lock(&gate);
                if (owned.fetch_add(1) != 0) overlap = true;
                owned.fetch_sub(1);
                keel_wait_gate_unlock(&gate);
            }
        });
    }
    for (auto& worker : workers) worker.join();
    check(!overlap, "the wait gate never admits two owners");
    keel_wait_gate_destroy(&gate);
}

static void test_mpmc_arm_rendezvous_retire() {
    constexpr unsigned rounds = 1000;
    auto* channel = keel_mpmc_chan_create(0);
    check(channel != nullptr, "create armed rendezvous retire channel");
    for (unsigned round = 0; round < rounds; ++round) {
        keel_wait_op_t recv_op;
        keel_wait_op_t send_op;
        keel_carrier_wait_node_t recv_node{};
        keel_carrier_wait_node_t send_node{};
        int64_t value = -1;
        keel_wait_status_t recv_status = KEEL_SYNC_WAIT_CLOSED;
        keel_wait_status_t send_status = KEEL_SYNC_WAIT_CLOSED;
        std::binary_semaphore receiver_armed{0};
        std::binary_semaphore sender_go{0};
        std::thread receiver([&] {
            check(keel_wait_op_init(&recv_op), "initialize receiver rendezvous wait op");
            check(!keel_mpmc_chan_wait_op_arm_recv(channel, &recv_op, &recv_node, &value,
                                                   &recv_status),
                  "receiver arm completed before rendezvous");
            receiver_armed.release();
            check(keel_wait_op_park(&recv_op, static_cast<uint64_t>(after(5 * second))) ==
                      KEEL_WAIT_COMPLETED,
                  "receiver arm did not complete");
            keel_mpmc_chan_wait_op_cancel_recv(channel, &recv_op, &recv_node);
            keel_wait_op_destroy(&recv_op);
        });
        std::thread sender([&] {
            sender_go.acquire();
            check(keel_wait_op_init(&send_op), "initialize sender rendezvous wait op");
            /* A queued receiver makes the sender's initial probe an immediate
             * rendezvous. Either path must still complete exactly once. */
            bool completed = keel_mpmc_chan_wait_op_arm_send(
                channel, static_cast<int64_t>(round + 1), &send_op, &send_node, &send_status);
            if (!completed) {
                check(keel_wait_op_park(&send_op, static_cast<uint64_t>(after(5 * second))) ==
                          KEEL_WAIT_COMPLETED,
                      "sender arm did not complete");
            }
            keel_mpmc_chan_wait_op_cancel_send(channel, &send_op, &send_node);
            keel_wait_op_destroy(&send_op);
        });
        receiver_armed.acquire();
        sender_go.release();
        receiver.join();
        sender.join();
        check(value == static_cast<int64_t>(round + 1),
              "armed rendezvous lost the transferred value");
        check(recv_status == KEEL_WAIT_PENDING, "receiver arm unexpectedly completed inline");
    }
    /* Simultaneous arming exercises the narrower path where one probe misses
     * and the waiter is resolved inside channel_register(), retiring the
     * armed actor rather than a queued peer. */
    constexpr unsigned races = 2000;
    for (unsigned round = 0; round < races; ++round) {
        keel_wait_op_t recv_op;
        keel_wait_op_t send_op;
        keel_carrier_wait_node_t recv_node{};
        keel_carrier_wait_node_t send_node{};
        int64_t value = -1;
        keel_wait_status_t recv_status = KEEL_SYNC_WAIT_CLOSED;
        keel_wait_status_t send_status = KEEL_SYNC_WAIT_CLOSED;
        std::counting_semaphore<2> start{0};
        std::thread receiver([&] {
            check(keel_wait_op_init(&recv_op), "initialize racing receiver wait op");
            start.acquire();
            bool completed = keel_mpmc_chan_wait_op_arm_recv(channel, &recv_op, &recv_node,
                                                             &value, &recv_status);
            if (!completed) {
                check(keel_wait_op_park(&recv_op, static_cast<uint64_t>(after(5 * second))) ==
                          KEEL_WAIT_COMPLETED,
                      "racing receiver arm did not complete");
            }
            check(value == static_cast<int64_t>(round + 1),
                  "racing receiver lost the rendezvous value");
            keel_mpmc_chan_wait_op_cancel_recv(channel, &recv_op, &recv_node);
            keel_wait_op_destroy(&recv_op);
        });
        std::thread sender([&] {
            check(keel_wait_op_init(&send_op), "initialize racing sender wait op");
            start.acquire();
            bool completed = keel_mpmc_chan_wait_op_arm_send(
                channel, static_cast<int64_t>(round + 1), &send_op, &send_node, &send_status);
            if (!completed) {
                check(keel_wait_op_park(&send_op, static_cast<uint64_t>(after(5 * second))) ==
                          KEEL_WAIT_COMPLETED,
                      "racing sender arm did not complete");
            }
            keel_mpmc_chan_wait_op_cancel_send(channel, &send_op, &send_node);
            keel_wait_op_destroy(&send_op);
        });
        start.release();
        start.release();
        receiver.join();
        sender.join();
    }
    keel_mpmc_chan_destroy(channel);
}

struct ReservedSelectTest {
    keel_mpmc_chan_t* channel;
    keel_completion_t select_parked;
    keel_completion_t select_done;
    keel_completion_t sender_parked;
    keel_completion_t sender_done;
    keel_completion_t cleanup_done;
    int64_t deadline;
    keel_wait_status_t select_status = KEEL_SYNC_WAIT_CLOSED;
    keel_wait_status_t send_status = KEEL_SYNC_WAIT_CLOSED;
    keel_wait_status_t cleanup_status = KEEL_SYNC_WAIT_CLOSED;
    size_t winner = KEEL_WAIT_NO_ARM;
    int64_t first = -1;
    int64_t second = -1;
    int64_t cleanup = -1;
};

static void reserved_select_receiver(void* arg) {
    auto& test = *static_cast<ReservedSelectTest*>(arg);
    keel_select_arm_t arms[2] = {
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {test.channel, &test.first}}},
        {.kind = KEEL_SELECT_RECV, .as = {.recv = {test.channel, &test.second}}},
    };
    keel_carrier_set_switch_observer(announce_park, &test.select_parked);
    test.select_status = keel_select_wait(arms, 2, nullptr, test.deadline, &test.winner);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    check(test.select_status == KEEL_WAIT_OK && (test.winner == 0 || test.winner == 1),
          "a reserved rendezvous select did not complete through one receive arm");
    keel_completion_signal(&test.select_done);
}

static void reserved_select_sender(void* arg) {
    auto& test = *static_cast<ReservedSelectTest*>(arg);
    keel_carrier_set_switch_observer(announce_park, &test.sender_parked);
    test.send_status = keel_mpmc_chan_send_wait(test.channel, 7, nullptr, test.deadline);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    check(test.send_status == KEEL_WAIT_OK, "the queued ordinary sender did not complete");
    keel_completion_signal(&test.sender_done);
}

static void reserved_select_cleanup_receiver(void* arg) {
    auto& test = *static_cast<ReservedSelectTest*>(arg);
    test.cleanup_status = keel_mpmc_chan_recv_wait(test.channel, &test.cleanup, nullptr,
                                                   test.deadline);
    check(test.cleanup_status == KEEL_WAIT_OK && test.cleanup == 7,
          "the ordinary sender did not retain its value until another receiver arrived");
    keel_completion_signal(&test.cleanup_done);
}

static void check_reserved_select(bool commit) {
    ReservedSelectTest test{
        keel_mpmc_chan_create_with_permits(0),
        {}, {}, {}, {}, {},
        after(5 * second),
    };
    check(test.channel, "create reserved select-group channel");
    for (auto* event : {&test.select_parked, &test.select_done, &test.sender_parked,
                        &test.sender_done, &test.cleanup_done}) {
        keel_completion_init(event);
    }
    auto* scheduler = keel_ws_sched_create(2, 0);
    check(scheduler, "create reserved select-group scheduler");
    check(keel_ws_sched_spawn(scheduler, reserved_select_receiver, &test) == KEEL_SPAWN_OK,
          "spawn select with duplicate receive arms");
    check(keel_completion_wait(&test.select_parked, nullptr, test.deadline) == KEEL_WAIT_OK,
          "duplicate receive arms did not park");
    check(keel_mpmc_chan_reserve_wait(test.channel, nullptr, test.deadline) == KEEL_WAIT_OK,
          "reservation did not claim the parked selection");

    check(keel_ws_sched_spawn(scheduler, reserved_select_sender, &test) == KEEL_SPAWN_OK,
          "spawn ordinary sender beside the reservation");
    check(keel_completion_wait(&test.sender_parked, nullptr, test.deadline) == KEEL_WAIT_OK,
          "an ordinary sender consumed a reserved selection arm instead of parking");
    check(!keel_completion_is_done(&test.select_done),
          "an ordinary sender completed the reserved selection before the permit resolved");

    if (commit) {
        keel_mpmc_chan_finish_permit(test.channel, true, 42);
        check(keel_completion_wait(&test.select_done, nullptr, test.deadline) == KEEL_WAIT_OK,
              "committing the permit did not complete the reserved selection");
        int64_t received = test.winner == 0 ? test.first : test.second;
        int64_t untouched = test.winner == 0 ? test.second : test.first;
        check(received == 42 && untouched == -1,
              "committing the permit did not deliver to exactly one selection arm");
        check(!keel_completion_is_done(&test.sender_done),
              "committing the permit released the ordinary sender early");
        check(keel_ws_sched_spawn(scheduler, reserved_select_cleanup_receiver, &test) == KEEL_SPAWN_OK,
              "spawn cleanup receiver for the parked ordinary sender");
        check(keel_completion_wait(&test.cleanup_done, nullptr, test.deadline) == KEEL_WAIT_OK &&
                  keel_completion_wait(&test.sender_done, nullptr, test.deadline) == KEEL_WAIT_OK,
              "cleanup receiver did not release the ordinary sender");
    } else {
        keel_mpmc_chan_finish_permit(test.channel, false, 0);
        check(keel_completion_wait(&test.select_done, nullptr, test.deadline) == KEEL_WAIT_OK &&
                  keel_completion_wait(&test.sender_done, nullptr, test.deadline) == KEEL_WAIT_OK,
              "dropping the permit did not release exactly one reserved receive arm");
        int64_t received = test.winner == 0 ? test.first : test.second;
        int64_t untouched = test.winner == 0 ? test.second : test.first;
        check(received == 7 && untouched == -1,
              "dropping the permit did not let the queued send reach exactly one arm");
    }
    check(keel_ws_sched_wait_idle(scheduler, test.deadline), "reserved select-group tasks did not drain");
    keel_ws_sched_destroy(scheduler);
    keel_mpmc_chan_destroy(test.channel);
}

static void test_reserved_select_group() {
    check_reserved_select(true);
    check_reserved_select(false);
}

static void test_reserved_select_registration_order() {
    for (bool sender_first : {true, false}) {
        auto* channel = keel_mpmc_chan_create_with_permits(0);
        check(channel, "create reservation registration channel");
        keel_wait_op_t recv_op;
        check(keel_wait_op_init(&recv_op), "initialize reservation registration operation");
        keel_carrier_wait_node_t first_node{}, second_node{}, send_node{};
        keel_wait_status_t status = KEEL_WAIT_PENDING;
        int64_t first = -1, second_value = -1, drained = -1;
        std::binary_semaphore sender_armed{0};
        std::atomic<bool> sender_done{false};
        std::thread sender;
        check(!keel_mpmc_chan_wait_op_arm_recv(channel, &recv_op, &first_node, &first, &status),
              "first receive arm must register");
        check(keel_mpmc_chan_reserve_wait(channel, nullptr, after(5 * second)) == KEEL_WAIT_OK,
              "reserve the first receive arm");
        auto arm_sender = [&] {
            sender = std::thread([&] {
                keel_wait_op_t send_op;
                keel_wait_status_t send_status = KEEL_WAIT_PENDING;
                check(keel_wait_op_init(&send_op), "initialize sender operation");
                check(!keel_mpmc_chan_wait_op_arm_send(channel, 7, &send_op, &send_node,
                                                       &send_status),
                      "ordinary sender must remain queued");
                sender_armed.release();
                check(keel_wait_op_park(&send_op, static_cast<uint64_t>(after(5 * second))) ==
                          KEEL_WAIT_COMPLETED, "ordinary sender must complete once");
                sender_done = true;
                keel_mpmc_chan_wait_op_cancel_send(channel, &send_op, &send_node);
                keel_wait_op_destroy(&send_op);
            });
            check(sender_armed.try_acquire_for(std::chrono::seconds(5)),
                  "ordinary sender did not register in time");
        };
        auto arm_second = [&] {
            check(!keel_mpmc_chan_wait_op_arm_recv(channel, &recv_op, &second_node,
                                                   &second_value, &status),
                  "sibling receive arm must remain queued");
        };
        if (sender_first) { arm_sender(); arm_second(); }
        else { arm_second(); arm_sender(); }
        keel_wait_gate_lock(&recv_op.gate);
        check(recv_op.outcome == KEEL_WAIT_PENDING, "reserved selection completed early");
        keel_wait_gate_unlock(&recv_op.gate);
        check(!sender_done, "ordinary sender completed early");
        check(first == -1 && second_value == -1, "ordinary sender delivered before permit");

        keel_mpmc_chan_finish_permit(channel, true, 42);
        check(keel_wait_op_park(&recv_op, static_cast<uint64_t>(after(5 * second))) ==
                  KEEL_WAIT_COMPLETED &&
                  ((first == 42 && second_value == -1) || (first == -1 && second_value == 42)),
              "permit must deliver exactly once to the selection");
        keel_mpmc_chan_wait_op_cancel_recv(channel, &recv_op, &first_node);
        keel_mpmc_chan_wait_op_cancel_recv(channel, &recv_op, &second_node);
        check(keel_mpmc_chan_recv_wait(channel, &drained, nullptr, after(5 * second)) ==
                  KEEL_WAIT_OK && drained == 7,
              "another receiver must drain the ordinary sender");
        sender.join();
        check(sender_done, "ordinary sender did not finish");
        keel_wait_op_destroy(&recv_op);
        keel_mpmc_chan_destroy(channel);
    }
}

struct StickyCancelTest {
    keel_mpmc_chan_t* channel;
    int64_t reactor;
    keel_exec_rec_t* exec{};
    keel_completion_t parking{};
};

static int64_t trap_in_shield(void*) {
    keel_cancel_shield_enter(second);
    check(!keel_task_is_canceled(), "shield did not hide sticky cancellation");
    keel_trap("trap in cancellation shield");
    return 0;
}

static void sticky_cancel_task(void* arg) {
    auto& test = *static_cast<StickyCancelTest*>(arg);
    test.exec = keel_task_current_exec();
    check(test.exec && !keel_task_is_canceled(), "new task began canceled");
    keel_carrier_set_switch_observer(announce_park, &test.parking);
    int64_t value = -1;
    check(keel_mpmc_chan_recv_wait(test.channel, &value, nullptr, 0) == KEEL_SYNC_WAIT_CANCELED &&
          value == -1, "external task cancel did not interrupt the parked channel");
    keel_carrier_set_switch_observer(nullptr, nullptr);
    keel_task_cancel_current();
    check(keel_task_is_canceled(), "redundant cancellation cleared the sticky bit");

    check(keel_mpmc_chan_try_send(test.channel, 41), "could not seed ready channel");
    check(keel_mpmc_chan_recv_wait(test.channel, &value, nullptr, 0) == KEEL_SYNC_WAIT_CANCELED,
          "canceled task consumed a ready channel");
    keel_abi_select_arm_t arm{KEEL_SELECT_RECV, reinterpret_cast<int64_t>(test.channel), 0};
    int64_t status = -1;
    check(keel_abi_select_wait_inline_ex(&arm, 1, &value, &status) == -1 &&
          status == KEEL_SYNC_WAIT_CANCELED && value == -1,
          "canceled select ran its ready-channel fast path");
    auto waker = keel_coro_arm_waker();
    check(waker.target && !keel_coro_park_interruptible(waker, 0), "canceled park blocked");
    keel_coro_disarm_waker(waker);
    keel_waker_release(waker);
    check(keel_io_reactor_sleep_ns(test.reactor, second) == KEEL_IO_CANCELED,
          "canceled sleep did not short-circuit");

    uint64_t outer = keel_cancel_shield_enter(second);
    check(!keel_task_is_canceled() &&
          keel_mpmc_chan_recv_wait(test.channel, &value, nullptr, 0) == KEEL_WAIT_OK && value == 41 &&
          keel_io_reactor_sleep_ns(test.reactor, 1'000'000) == KEEL_IO_OK,
          "shield did not allow cleanup channel and timer work");
    uint64_t nested = keel_cancel_shield_enter(3'000'000);
    check(keel_mpmc_chan_recv_wait(test.channel, &value, nullptr, 0) == KEEL_SYNC_WAIT_TIMED_OUT &&
          keel_io_reactor_sleep_ns(test.reactor, second) == KEEL_IO_WOULD_BLOCK,
          "nested shield did not bound channel and reactor waits");
    keel_cancel_shield_leave(nested);
    check(!keel_task_is_canceled(), "leaving nested shield restored cancellation too early");
    keel_cancel_shield_leave(outer);
    check(keel_task_is_canceled(), "leaving outer shield lost sticky cancellation");

    check(!keel_rt_isolate_call(trap_in_shield, nullptr, nullptr, nullptr, nullptr, nullptr) &&
          keel_task_is_canceled(), "trap left an abandoned cancellation shield active");
}

static void cancel_parked_sleep(void* arg) {
    auto& test = *static_cast<StickyCancelTest*>(arg);
    test.exec = keel_task_current_exec();
    keel_carrier_set_switch_observer(announce_park, &test.parking);
    check(keel_io_reactor_sleep_ns(test.reactor, 10 * second) == KEEL_IO_CANCELED,
          "sticky cancellation did not retire the parked reactor timer");
    keel_carrier_set_switch_observer(nullptr, nullptr);
}

static void test_sticky_cancel_and_shields() {
    auto* scheduler = keel_ws_sched_create(2, 0);
    StickyCancelTest test{keel_mpmc_chan_create(1), keel_io_reactor_create()};
    check(scheduler && test.channel && test.reactor, "could not create task cancellation resources");
    for (auto task : {sticky_cancel_task, cancel_parked_sleep}) {
        keel_completion_init(&test.parking);
        check(keel_ws_sched_spawn(scheduler, task, &test) == KEEL_SPAWN_OK,
              "could not spawn a task to cancel");
        check(keel_completion_wait(&test.parking, nullptr, after(5 * second)) == KEEL_WAIT_OK,
              "cancelable task did not park");
        keel_task_cancel_exec(test.exec);
        check(keel_ws_sched_wait_idle(scheduler, after(5 * second)), "canceled task did not finish");
    }
    keel_ws_sched_destroy(scheduler);
    keel_io_reactor_destroy(test.reactor);
    keel_mpmc_chan_destroy(test.channel);
}

static void test_cancel_subscription_outlives_task() {
    struct Probe {
        keel_cancel_state_t token;
        keel_cancel_subscription_t* subscription = nullptr;
        keel_exec_rec_t* exec = nullptr;
        std::atomic<int> hits{0};
    } probe;
    keel_cancel_init(&probe.token, nullptr, 0);
    auto subscribe = +[](void* arg) {
        auto& state = *static_cast<Probe*>(arg);
        state.exec = keel_task_current_exec();
        state.subscription = keel_cancel_subscribe(&state.token, count_cancel, &state.hits);
    };
    auto* scheduler = keel_local_sched_create(1);
    check(scheduler && keel_local_sched_spawn(scheduler, subscribe, &probe) == KEEL_SPAWN_OK &&
          keel_local_sched_wait_idle(scheduler, after(5 * second)), "could not finish subscriber task");
    keel_local_sched_destroy(scheduler);
    check(probe.exec && probe.subscription, "task did not register cancellation");
    keel_task_cancel_exec(probe.exec);
    check(probe.hits == 1, "subscription lost the sticky signal after the task returned");
    keel_cancel_unsubscribe(probe.subscription);
}

static void test_task_cancel_after_triggering_current_token() {
    struct Probe {
        std::array<keel_cancel_source_t, 3> sources{};
        keel_completion_t parking{};
        keel_exec_rec_t* exec = nullptr;
        keel_carrier_waker_t waker{};
        std::atomic<size_t> notified{0};
    } probe;
    keel_completion_init(&probe.parking);
    auto run = +[](void* arg) {
        auto& state = *static_cast<Probe*>(arg);
        state.exec = keel_task_current_exec();
        auto* current = keel_cancel_current();
        check(current, "worker has a current task token");
        keel_cancel_trigger(current);
        check(keel_cancel_is_canceled(current) && !keel_task_is_canceled(),
              "triggering the token leaves the task's sticky flag clear");

        const auto carrier = keel_current_carrier();
        state.waker = carrier.hooks->arm(carrier.carrier);
        check(state.waker.target, "arm the worker's raw park");
        auto notify = +[](void* ctx) {
            auto& state = *static_cast<Probe*>(ctx);
            if (++state.notified == state.sources.size()) keel_waker_wake(state.waker);
        };
        std::array<keel_cancel_subscription_t*, 3> subscriptions{};
        for (size_t i = 0; i < state.sources.size(); ++i) {
            keel_cancel_source_init(&state.sources[i]);
            subscriptions[i] = keel_cancel_subscribe(keel_cancel_source_token(&state.sources[i]), notify, &state);
            check(subscriptions[i], "subscribe to an independent token after triggering the current token");
        }
        keel_carrier_set_switch_observer(announce_park, &state.parking);
        bool woke = carrier.hooks->park(carrier.carrier, state.waker, after(5 * second));
        keel_carrier_set_switch_observer(nullptr, nullptr);
        check(woke && keel_task_is_canceled(), "subscription callbacks wake the raw park after task cancellation");
        for (auto* subscription : subscriptions) keel_cancel_unsubscribe(subscription);
        carrier.hooks->disarm(carrier.carrier, state.waker);
        keel_waker_release(state.waker);
        std::atomic<int> late{0};
        check(!keel_cancel_subscribe(keel_cancel_source_token(&state.sources.front()), count_cancel, &late) &&
                  late == 1,
              "a late subscriber observes sticky cancellation immediately");
    };
    auto* scheduler = keel_ws_sched_create(2, 0);
    check(scheduler && keel_ws_sched_spawn(scheduler, run, &probe) == KEEL_SPAWN_OK,
          "spawn a task with independent cancellation subscriptions");
    check(keel_completion_wait(&probe.parking, nullptr, after(5 * second)) == KEEL_WAIT_OK,
          "task registered every callback and reached raw park");
    keel_task_cancel_exec(probe.exec);
    check(probe.notified == probe.sources.size(), "task cancellation notifies every subscriber exactly once");
    check(keel_ws_sched_wait_idle(scheduler, after(5 * second)), "notified task finishes");
    keel_ws_sched_destroy(scheduler);
}

struct ScopeGuardTest {
    keel_local_sched_t* scheduler;
    keel_cleanup_reason_t reason;
    keel_completion_t child_parked{}, parent_parked{}, cancel_observed{}, allow_exit{};
    std::atomic<bool> child_done{false}, parent_done{false};
    bool outer_defer = false;
    bool outer_errdefer = false;
};

static int guard_child(keel_cancel_state_t*, void* arg, int64_t*) {
    auto& test = *static_cast<ScopeGuardTest*>(arg);
    keel_carrier_set_switch_observer(announce_park, &test.child_parked);
    auto status = keel_completion_wait(&test.allow_exit, nullptr, 0);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    if (test.reason == KEEL_CLEANUP_NORMAL) {
        check(status == KEEL_WAIT_OK && !keel_task_is_canceled(), "normal scope canceled its child");
    } else {
        check(status == KEEL_SYNC_WAIT_CANCELED && keel_task_is_canceled(), "scope did not cancel its child");
        keel_completion_signal(&test.cancel_observed);
        uint64_t shield = keel_cancel_shield_enter(5 * second);
        check(keel_completion_wait(&test.allow_exit, nullptr, 0) == KEEL_WAIT_OK,
              "scope child could not finish shielded cleanup");
        keel_cancel_shield_leave(shield);
        check(keel_task_is_canceled(), "scope child lost cancellation after cleanup");
    }
    test.child_done = true;
    return 0;
}

static void check_guard_drained(void* arg, keel_cleanup_reason_t reason) {
    auto& test = *static_cast<ScopeGuardTest*>(arg);
    check(reason == test.reason && test.child_done && !test.parent_done,
          "parent cleanup ran before TaskScope reached quiescence");
    test.outer_defer = true;
}

static void record_scope_errdefer(void* arg, keel_cleanup_reason_t reason) {
    auto& test = *static_cast<ScopeGuardTest*>(arg);
    check(reason == test.reason && test.child_done, "errdefer ran before TaskScope joined");
    test.outer_errdefer = true;
}

static int64_t run_scope_guard(void* arg) {
    auto& test = *static_cast<ScopeGuardTest*>(arg);
    auto* mark = keel_cleanup_top();
    keel_cleanup_node_t defer, errdefer;
    keel_cleanup_push(&defer, KEEL_CLEANUP_KIND_DEFER, check_guard_drained, &test);
    keel_cleanup_push(&errdefer, KEEL_CLEANUP_KIND_ERRDEFER, record_scope_errdefer, &test);
    keel_task_scope_guard_t guard;
    check(keel_task_scope_guard_enter_local(&guard, test.scheduler, 0) &&
          keel_task_scope_guard_spawn(&guard, guard_child, &test) == KEEL_SPAWN_OK,
          "could not create guarded TaskScope and spawn a child");
    check(keel_completion_wait(&test.child_parked, nullptr, after(5 * second)) == KEEL_WAIT_OK,
          "guarded TaskScope child did not park");
    keel_carrier_set_switch_observer(announce_park, &test.parent_parked);
    if (test.reason == KEEL_CLEANUP_TRAP) {
        keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap inside TaskScope");
    }
    if (test.reason == KEEL_CLEANUP_CANCEL) keel_task_cancel_current();
    if (test.reason == KEEL_CLEANUP_NORMAL) {
        check(keel_task_scope_guard_leave(&guard, test.reason) == 0, "normal TaskScope join failed");
    }
    keel_cleanup_unwind_to(mark, test.reason);
    check(!guard.scope, "TaskScope guard retained ownership after join");
    return 7;
}

static void scope_guard_parent(void* arg) {
    auto& test = *static_cast<ScopeGuardTest*>(arg);
    keel_trap_info_t trap{};
    int64_t result = 0;
    bool ok = keel_rt_isolate_call(run_scope_guard, &test, nullptr, nullptr, &result, &trap);
    keel_carrier_set_switch_observer(nullptr, nullptr);
    check(test.reason == KEEL_CLEANUP_TRAP
              ? !ok && trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC && result == 0
              : ok && result == 7,
          "TaskScope did not preserve the parent outcome");
    check(test.child_done && test.outer_defer && !keel_cleanup_top() &&
          test.outer_errdefer == (test.reason != KEEL_CLEANUP_NORMAL) &&
          keel_task_is_canceled() == (test.reason == KEEL_CLEANUP_CANCEL),
          "TaskScope did not fully clean up before restoring the parent");
    test.parent_done = true;
}

static void test_task_scope_guard() {
    auto* scheduler = keel_local_sched_create(0);
    check(scheduler, "could not create TaskScope guard scheduler");
    for (auto reason : {KEEL_CLEANUP_NORMAL, KEEL_CLEANUP_ERROR, KEEL_CLEANUP_CANCEL, KEEL_CLEANUP_TRAP}) {
        ScopeGuardTest test{scheduler, reason};
        check(keel_local_sched_spawn(scheduler, scope_guard_parent, &test) == KEEL_SPAWN_OK,
              "could not spawn TaskScope guard owner");
        std::thread release([&] {
            check(keel_completion_wait(&test.parent_parked, nullptr, after(5 * second)) == KEEL_WAIT_OK,
                  "parent did not park to join its guarded child");
            if (reason != KEEL_CLEANUP_NORMAL) {
                check(keel_completion_wait(&test.cancel_observed, nullptr, after(5 * second)) == KEEL_WAIT_OK,
                      "guard did not cancel its unfinished child");
            }
            check(!test.parent_done, "guard returned before its child could finish");
            keel_completion_signal(&test.allow_exit);
        });
        check(keel_local_sched_wait_idle(scheduler, after(10 * second)) && test.parent_done,
              "guarded TaskScope did not drain");
        release.join();
    }
    keel_local_sched_destroy(scheduler);
}

static void test_task_scope_guard_native_unwind() {
    struct Trap {};
    struct Guard {
        keel_task_scope_guard_t scope;

        explicit Guard(keel_local_sched_t* scheduler) {
            check(keel_task_scope_guard_enter_local(&scope, scheduler, 0),
                  "could not create a TaskScope guard for native unwinding");
        }

        ~Guard() {
            check(!scope.scope && scope.result == -1,
                  "trap cleanup did not cancel and release the native TaskScope");
            check(keel_task_scope_guard_leave(&scope, KEEL_CLEANUP_NORMAL) == -1,
                  "TaskScope destructor did not preserve the trap cleanup result");
        }
    };
    auto* scheduler = keel_local_sched_create(0);
    check(scheduler, "could not create native unwind TaskScope scheduler");
    auto* mark = keel_cleanup_top();
    bool ok = keel_rt_isolate_call_unwind([](void* arg) -> int64_t {
        try {
            Guard guard(static_cast<keel_local_sched_t*>(arg));
            keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap inside native TaskScope");
        } catch (const Trap&) {
            return 0;
        }
        std::abort();
    }, scheduler, [] { throw Trap{}; });
    check(!ok && keel_cleanup_top() == mark, "native TaskScope trap did not restore the caller's chain");
    keel_local_sched_destroy(scheduler);
}

#if !defined(_WIN32)
struct PoisonScene {
    keel_mutex_t mutex;
    keel_rwlock_t rwlock;
    std::atomic<bool> observed_lock{false};
};

static keel_trap_decision_t inspect_locked_trap(void* arg, const keel_trap_info_t* info, bool locked) {
    auto& scene = *static_cast<PoisonScene*>(arg);
    check(locked && info->holding_shared_lock && info->kind == KEEL_TRAP_KIND_EXPLICIT_PANIC,
          "ErrorManager did not observe the write locks and typed panic");
    scene.observed_lock = true;
    return KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static void unlock_in_defer(void* arg, keel_cleanup_reason_t reason) {
    check(reason == KEEL_CLEANUP_TRAP, "write unlock defer did not run on trap");
    keel_rwlock_write_unlock(static_cast<keel_rwlock_t*>(arg));
}

static int64_t trap_with_shared_locks(void* arg) {
    auto& scene = *static_cast<PoisonScene*>(arg);
    check(keel_mutex_lock(&scene.mutex) && keel_rwlock_write_lock(&scene.rwlock),
          "could not take both shared write locks");
    keel_cleanup_node_t unlock;
    keel_cleanup_push(&unlock, KEEL_CLEANUP_KIND_DEFER, unlock_in_defer, &scene.rwlock);
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "panic while writing shared state");
    return 0;
}

static void shared_lock_panic_task(void* arg) {
    keel_rt_isolate_call(trap_with_shared_locks, arg, inspect_locked_trap, arg, nullptr, nullptr);
    _exit(0);
}

static void test_shared_lock_auto_poisoning() {
    void* memory = mmap(nullptr, sizeof(PoisonScene), PROT_READ | PROT_WRITE,
                        MAP_ANONYMOUS | MAP_SHARED, -1, 0);
    check(memory != MAP_FAILED, "could not share locks with trap subprocess");
    auto* scene = new (memory) PoisonScene{};
    keel_mutex_init(&scene->mutex);
    keel_rwlock_init(&scene->rwlock);

    pid_t child = fork();
    check(child >= 0, "could not fork shared lock trap subprocess");
    if (child == 0) {
        auto* scheduler = keel_local_sched_create(1);
        check(scheduler && keel_local_sched_spawn(scheduler, shared_lock_panic_task, scene) == KEEL_SPAWN_OK,
              "could not spawn shared lock trap task");
        (void)keel_local_sched_wait_idle(scheduler, after(5 * second));
        _exit(0);
    }
    int status = 0;
    check(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 101,
          "shared-lock trap did not override the isolation decision");
    check(scene->observed_lock && scene->mutex.poisoned && scene->rwlock.poisoned &&
          scene->mutex.locked == 0 && scene->rwlock.state == 0,
          "trap did not poison and release both shared write locks");

    keel_trap_info_t info{};
    auto acquire_mutex = +[](void* arg) -> int64_t { return keel_mutex_lock(&static_cast<PoisonScene*>(arg)->mutex); };
    auto read_lock = +[](void* arg) -> int64_t { return keel_rwlock_read_lock(&static_cast<PoisonScene*>(arg)->rwlock); };
    auto write_lock = +[](void* arg) -> int64_t { return keel_rwlock_write_lock(&static_cast<PoisonScene*>(arg)->rwlock); };
    for (auto reenter : {acquire_mutex, read_lock, write_lock}) {
        check(!keel_rt_isolate_call(reenter, scene, nullptr, nullptr, nullptr, &info) &&
              info.kind == KEEL_TRAP_KIND_POISONED_LOCK && !info.holding_shared_lock,
              "reacquiring an automatically poisoned lock did not raise PoisonedLock");
    }
    scene->~PoisonScene();
    check(munmap(memory, sizeof(PoisonScene)) == 0, "could not release shared lock test storage");
}
#endif

int main() {
#if !defined(_WIN32)
    test_shared_lock_auto_poisoning();
#endif
    test_cancel_subscriptions();
    test_sticky_cancel_and_shields();
    test_cancel_subscription_outlives_task();
    test_task_cancel_after_triggering_current_token();
    test_task_scope_guard();
    test_task_scope_guard_native_unwind();
    test_mpmc_cross_carrier();
    test_mpmc_vyukov_stress();
    test_mpmc_exact_capacity();
    test_mpmc_close_wakes_parked();
    test_mpmc_capacity_stress(1);
    test_mpmc_capacity_stress(3);
    test_mpmc_close_drains_accepted(1);
    test_mpmc_close_drains_accepted(3);
    test_mpmc_select_lock_free_wakeup();
    test_select_arms();
    test_select_fast_path();
    test_select_rendezvous();
    test_select_four_workers();
    test_select_races(false);
    test_select_races(true);
    test_ordered_select_explicit_deadline();
    test_tick_free_expired_scope_cancel();
    test_abi_select_pre_ready();
    test_abi_select_inline_fast_path();
    test_abi_select_inline_ex_channel_fast_path();
    test_abi_select_closed();
    test_abi_select_ticks();
    test_abi_select_cancellation();
    test_abi_select_cross_carrier();
    test_channel_families();
    test_lock_handoffs();
    test_comutex_contention();
    test_once_retry();
    test_singleflight_and_once_map();
    test_structured_scopes();
    test_scope_deadlines();
    test_scope_exit_races();
    test_supervisor_drain();
    test_mpmc_wait_op_arm();
    test_mpmc_arm_rendezvous_retire();
    test_reserved_select_group();
    test_reserved_select_registration_order();
    test_buffered_direct_handoff_fifo();
    test_abi_select_channel_hammer();
    test_wait_gate_contention();
    return 0;
}
