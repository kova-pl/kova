#include "keel/runtime/rt_core.h"

#include <iostream>

namespace {

int g_failed = 0;

void check(bool cond, const char* msg) {
    if (!cond) {
        std::cerr << "[FAIL] " << msg << "\n";
        ++g_failed;
    }
}

void test_issue12_runtime_core() {
    keel_domain_t dom;
    keel_domain_boot(&dom, 1, 1024, 42);
    check(dom.accepting_tasks && dom.rng_seed == 42, "domain should boot cleanly");

    keel_task_scope_t scope;
    keel_task_scope_init(&scope, &dom, 0, 500000000LL, 512);
    check(scope.deadline_ns > 0, "task scope should compute monotonic deadline");
    check(keel_task_budget_charge(&scope, 300), "charge within budget should succeed");
    check(!keel_task_budget_charge(&scope, 300), "charge exceeding task budget should fail");
    check(dom.used_budget_bytes == 300, "domain ledger should reflect charged bytes");

    check(keel_rt_evaluate_trap("div_zero", "divide by 0") == KEEL_TRAP_ISOLATE_TASK,
          "normal trap must isolate single task");
    keel_rt_enter_shared_write_lock();
    check(keel_rt_evaluate_trap("oom", "budget") == KEEL_TRAP_POISON_AND_ABORT,
          "trap while holding shared write lock must escalate to PoisonAndAbort");
    keel_rt_exit_shared_write_lock();

    keel_domain_shutdown(&dom);
    check(!dom.accepting_tasks && dom.shutdown_count == 5 &&
              dom.shutdown_phases[0] == 1 && dom.shutdown_phases[4] == 5,
          "domain shutdown must execute all 5 reverse phases");
}

}  // namespace

int main() {
    test_issue12_runtime_core();

    if (g_failed == 0) {
        std::cout << "All keel runtime tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " runtime test(s) failed.\n";
    return 1;
}
