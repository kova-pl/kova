#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"

#include <iostream>

namespace {

int g_failed = 0;

void check(bool cond, const char* msg) {
    if (!cond) {
        std::cerr << "[FAIL] " << msg << "\n";
        ++g_failed;
    }
}

void test_issue13_chunk_abi_and_borrow_guard() {
    keel_chunk_mgr_t* mgr = keel_chunk_mgr_create(65536);
    check(mgr != nullptr, "chunk mgr create should succeed");
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(mgr, 64);
    check(ref.ptr != nullptr && keel_chunk_validate(ref), "allocated managed ref must validate");

    // O(1) bitmask header lookup
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ref.ptr);
    check(hdr != nullptr && hdr->mgr_id == mgr->mgr_id && hdr->live_objects == 1,
          "O(1) bitmask header lookup must recover chunk metadata");

    // Runtime RW borrow-count guard
    check(keel_borrow_read_begin(ref.ptr), "first shared read borrow should succeed");
    check(keel_borrow_read_begin(ref.ptr), "second shared read borrow should succeed");
    check(!keel_borrow_write_begin(ref.ptr), "mut write borrow during active read must conflict");
    keel_borrow_read_end(ref.ptr);
    keel_borrow_read_end(ref.ptr);

    check(keel_borrow_write_begin(ref.ptr), "exclusive write borrow should succeed once readers finish");
    check(!keel_borrow_read_begin(ref.ptr), "read borrow during active mut write must conflict");
    check(!keel_borrow_write_begin(ref.ptr), "reentrant mut write borrow must conflict");
    keel_borrow_write_end(ref.ptr);

    // Destroy advances generation and recycles chunk without munmap
    keel_chunk_mgr_destroy(mgr);
    check(!keel_chunk_validate(ref), "stale ref after destroy must fail generation validation");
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
    test_issue13_chunk_abi_and_borrow_guard();

    if (g_failed == 0) {
        std::cout << "All keel runtime tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " runtime test(s) failed.\n";
    return 1;
}
