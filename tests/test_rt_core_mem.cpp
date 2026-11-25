#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_core.h"

#include <array>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <thread>
#include <vector>

static void check(bool ok, const char* message) {
    if (!ok) {
        std::fprintf(stderr, "%s\n", message);
        std::abort();
    }
}

static void test_atomic_budget() {
    keel_domain_t domain;
    keel_domain_boot(&domain, 1, 1, 42);
    keel_task_scope_t shared_scope;
    keel_task_scope_init(&shared_scope, &domain, 0, 0, 1);
    std::atomic<unsigned> ready{0}, accepted{0};
    std::vector<std::thread> workers;
    for (unsigned i = 0; i < 4; ++i) {
        workers.emplace_back([&] {
            ready.fetch_add(1);
            while (ready.load() < 4) std::this_thread::yield();
            if (keel_task_budget_charge(&shared_scope, 1)) accepted.fetch_add(1);
        });
    }
    for (auto& worker : workers) worker.join();
    check(accepted == 1 && keel_domain_budget_used(&domain) == 1 &&
              shared_scope.budget_used == 1, "only one thread may charge the last byte");
    check(!keel_task_budget_charge(&shared_scope, INT64_MAX), "oversized charge is rejected");
    check(keel_task_budget_release(&shared_scope, 1) && keel_domain_budget_used(&domain) == 0,
          "budget release balances both ledgers");
    check(!keel_task_budget_release(&shared_scope, 1), "budget must not underflow");
    keel_domain_shutdown(&domain);
    check(!keel_task_budget_charge(&shared_scope, 1), "closed budget rejects charges");
}

static void test_domain_shutdown() {
    keel_domain_t domain;
    keel_domain_boot(&domain, 9, 20, 42);
    keel_task_scope_t scope;
    keel_task_scope_init(&scope, &domain, 0, 0, 0);
    check(keel_task_budget_charge(&scope, 20), "prime domain budget");
    std::vector<int> phases;
    auto hook = [](keel_domain_t* dom, keel_shutdown_phase_t phase, void* arg) {
        auto& observed = *static_cast<std::vector<int>*>(arg);
        check(!keel_domain_accepts_tasks(dom), "admission closes before all callbacks");
        check(keel_domain_budget_used(dom) == 20, "root budget exists through phase 5 callback");
        observed.push_back(phase);
        keel_domain_shutdown(dom);
    };
    for (int phase : {5, 3, 1, 4, 2, 2}) {
        check(keel_domain_on_shutdown(&domain, static_cast<keel_shutdown_phase_t>(phase), hook, &phases),
              "register shutdown callback");
    }
    keel_domain_shutdown(&domain);
    keel_domain_shutdown(&domain);
    check(phases == std::vector<int>({1, 2, 2, 3, 4, 5}) && domain.shutdown_count == 5 &&
              keel_domain_budget_used(&domain) == 0, "all phases run in strict order exactly once");
    check(!keel_domain_on_shutdown(&domain, KEEL_SHUTDOWN_FLUSH_TRACE, hook, &phases),
          "shutdown closes registration");
}

static void test_fatal_packet() {
    keel_fault_alloc_t fault;
    keel_fault_alloc_init(&fault, keel_system_allocator(), 0, 0);
    keel_allocator_t allocator = keel_fault_allocator(&fault);
    keel_alloc_err_t err;
    check(!allocator.alloc(allocator.ctx, {16, 8}, &err) && err == KEEL_ALLOC_OOM,
          "fault allocator exhausted");
    keel_rt_reset_fatal_packet_for_test();
    check(!keel_rt_get_fatal_packet(), "fatal packet starts empty");
    std::atomic<unsigned> winner{0};
    std::array<std::thread, 4> workers;
    for (unsigned i = 0; i < workers.size(); ++i) {
        workers[i] = std::thread([&, i] {
            char message[] = "allocation failed";
            if (keel_rt_record_fatal_packet("OOM", message, 56, i + 1)) {
                check(winner.exchange(i + 1) == 0, "first writer is unique");
            }
            message[0] = 'X';
        });
    }
    for (auto& worker : workers) worker.join();
    const keel_fatal_packet_t* packet = keel_rt_get_fatal_packet();
    check(packet && std::strcmp(packet->kind, "OOM") == 0 &&
              std::strcmp(packet->message, "allocation failed") == 0 && packet->domain_id == 56 &&
              packet->task_id == winner.load() && winner != 0 && packet->thread_id != 0 &&
              packet->timestamp_ns != 0 && fault.alloc_count == 0 && fault.injected_failures == 1,
          "capture the first complete packet using preallocated storage");
    check(!keel_rt_record_fatal_packet("other", "later trap", 0, 0), "first packet is immutable");
    keel_rt_reset_fatal_packet_for_test();
}

int main() {
    test_atomic_budget();
    test_domain_shutdown();
    test_fatal_packet();
}
