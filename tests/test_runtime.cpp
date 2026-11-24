#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"

#include <iostream>

namespace {

int g_failed = 0;

void check(bool cond, const char* msg) {
    if (!cond) {
        std::cerr << "[FAIL] " << msg << "\n";
        ++g_failed;
    }
}

void test_issue14_sso_arc_utf8_vec_and_cycle() {
    // 1. SSO + ARC String with UTF-8 validation and mid-codepoint slice rejection
    bool ok = false;
    const uint8_t bad_utf8[] = {0xFF, 0xFE};
    (void)keel_str_from_utf8(bad_utf8, 2, &ok);
    check(!ok, "invalid UTF-8 must be rejected");

    const char* cn = "龙骨Keel语言高性能后端运行时测试长字符串超过22字节触发ARC";
    keel_str_t s = keel_str_from_utf8(reinterpret_cast<const uint8_t*>(cn), std::char_traits<char>::length(cn), &ok);
    check(ok && (s.u.sso.meta & 0x80) != 0, "long UTF-8 string should use ARC storage");

    // Mid-codepoint slice (byte 1 inside 3-byte UTF-8 '龙') must fail!
    (void)keel_str_slice(s, 1, 6, &ok);
    check(!ok, "mid-codepoint UTF-8 slice must be rejected");

    // Valid codepoint boundary O(1) slice
    keel_str_t sl = keel_str_slice(s, 0, 6, &ok);
    check(ok && keel_str_len(sl) == 6, "valid UTF-8 slice should succeed");
    keel_str_release(sl);
    keel_str_release(s);

    // 2. Managed Vec iterator borrow guard
    keel_vec_i64_t vec;
    keel_vec_i64_init(&vec);
    check(keel_vec_i64_push(&vec, 10) && keel_vec_i64_push(&vec, 20), "vec push should succeed");
    keel_vec_i64_iter_begin(&vec);
    check(!keel_vec_i64_push(&vec, 30), "vec mutation during iteration must be blocked");
    keel_vec_i64_iter_end(&vec);
    check(keel_vec_i64_push(&vec, 30) && vec.len == 3, "vec push after iteration should succeed");
    keel_vec_i64_free(&vec);

    // 3. @derive(copy_from) cycle detection
    int dummy = 0;
    check(keel_copy_visit_enter(&dummy), "first visit should enter");
    check(!keel_copy_visit_enter(&dummy), "second visit to same node must detect cycle");
    keel_copy_visit_leave(&dummy);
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
    test_issue14_sso_arc_utf8_vec_and_cycle();

    if (g_failed == 0) {
        std::cout << "All keel runtime tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " runtime test(s) failed.\n";
    return 1;
}
