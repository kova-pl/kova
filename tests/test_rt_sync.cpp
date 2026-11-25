#include "keel/runtime/rt_conc.h"

#include <array>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <thread>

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

int main() {
    test_cancel_subscriptions();
    return 0;
}
