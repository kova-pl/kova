#include "keel/runtime/rt_test.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"
#include "keel/runtime/rt_coro.h"
#include <vector>

#include <iostream>

namespace {

int g_failed = 0;

void check(bool cond, const char* msg) {
    if (!cond) {
        std::cerr << "[FAIL] " << msg << "\n";
        ++g_failed;
    }
}

struct CoroTrace {
    std::vector<int> log;
};

void coro_worker_a(void* arg) {
    auto* t = static_cast<CoroTrace*>(arg);
    t->log.push_back(1);
    keel_coro_yield();
    t->log.push_back(3);
}

void coro_worker_b(void* arg) {
    auto* t = static_cast<CoroTrace*>(arg);
    t->log.push_back(2);
    keel_coro_yield();
    t->log.push_back(4);
}

void test_issue15_stackful_coro_and_task_mgr() {
    keel_task_mgr_t mgr;
    keel_task_mgr_init(&mgr, KEEL_CONC_LOCAL, 2);

    CoroTrace trace;
    check(keel_task_mgr_spawn(&mgr, coro_worker_a, &trace) == KEEL_SPAWN_OK, "spawn A should succeed");
    check(keel_task_mgr_spawn(&mgr, coro_worker_b, &trace) == KEEL_SPAWN_OK, "spawn B should succeed");
    check(keel_task_mgr_spawn(&mgr, coro_worker_a, &trace) == KEEL_SPAWN_OVERLOADED,
          "exceeding max_tasks must return KEEL_SPAWN_OVERLOADED backpressure");

    keel_task_mgr_run_all(&mgr);
    check(trace.log.size() == 4 && trace.log[0] == 1 && trace.log[1] == 2 &&
              trace.log[2] == 3 && trace.log[3] == 4,
          "x86_64 stackful coroutines must interleave [1, 2, 3, 4] via yield/resume");

    keel_task_mgr_shutdown(&mgr);
    check(keel_task_mgr_spawn(&mgr, coro_worker_a, &trace) == KEEL_SPAWN_SHUTTING_DOWN,
          "spawn after shutdown must return KEEL_SPAWN_SHUTTING_DOWN");

    keel_chan_i64_t ch;
    keel_chan_i64_init(&ch, 2);
    check(keel_chan_i64_try_send(&ch, 10) && keel_chan_i64_try_send(&ch, 20), "channel send within cap");
    check(!keel_chan_i64_try_send(&ch, 30), "bounded channel must reject when full");
    int64_t v1 = 0, v2 = 0;
    check(keel_chan_i64_try_recv(&ch, &v1) && keel_chan_i64_try_recv(&ch, &v2) && v1 == 10 && v2 == 20,
          "channel recv FIFO order");
    keel_chan_i64_free(&ch);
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


static void test_rt_map_set_fixed_vec() {
    keel_map_i64_t m;
    keel_map_i64_init(&m, 0x123456789abcdef0ULL);
    for (int64_t i = 0; i < 40; ++i) check(keel_map_i64_put(&m, i, i * 10), "map put");
    int64_t out = 0;
    check(keel_map_i64_get(&m, 25, &out) && out == 250, "map get 25 == 250");
    check(keel_map_i64_remove(&m, 25) && !keel_map_i64_get(&m, 25, &out), "map remove 25");
    keel_map_i64_free(&m);

    keel_set_i64_t s;
    keel_set_i64_init(&s, 42);
    check(keel_set_i64_insert(&s, 7) && keel_set_i64_contains(&s, 7) && !keel_set_i64_contains(&s, 8), "set ops");
    keel_set_i64_free(&s);

    keel_fixed_vec_i64_t fv;
    keel_fixed_vec_i64_init(&fv, 2);
    check(keel_fixed_vec_i64_try_push(&fv, 10) && keel_fixed_vec_i64_try_push(&fv, 20), "fixed_vec push");
    check(!keel_fixed_vec_i64_try_push(&fv, 30), "fixed_vec rejects overflow");
    int64_t popped = 0;
    check(keel_fixed_vec_i64_pop(&fv, &popped) && popped == 20, "fixed_vec pop");
}


static void test_rt_atomic_mutex_rwlock() {
    keel_atomic_i64_t a = {0};
    keel_atomic_i64_store(&a, 10, KEEL_MEM_RELEASE);
    check(keel_atomic_i64_fetch_add(&a, 5, KEEL_MEM_ACQ_REL) == 10, "atomic fetch_add returns old");
    check(keel_atomic_i64_load(&a, KEEL_MEM_ACQUIRE) == 15, "atomic load == 15");
    int64_t exp = 15;
    check(keel_atomic_i64_cas(&a, &exp, 42, KEEL_MEM_SEQ_CST) && keel_atomic_i64_load(&a, KEEL_MEM_SEQ_CST) == 42, "atomic cas");

    keel_mutex_t mtx;
    keel_mutex_init(&mtx);
    check(keel_mutex_lock(&mtx), "mutex lock");
    keel_mutex_unlock(&mtx);
    keel_mutex_mark_poisoned(&mtx);
    check(!keel_mutex_lock(&mtx), "poisoned mutex rejects lock");

    keel_rwlock_t rw;
    keel_rwlock_init(&rw);
    check(keel_rwlock_read_lock(&rw) && keel_rwlock_read_lock(&rw), "rwlock multiple readers");
    keel_rwlock_read_unlock(&rw);
    keel_rwlock_read_unlock(&rw);
    check(keel_rwlock_write_lock(&rw), "rwlock write lock");
    keel_rwlock_write_unlock(&rw);
}


static int g_timer_fired_count = 0;
static void on_manual_timer(void* ctx) { (void)ctx; g_timer_fired_count++; }
static bool dummy_fuzz_target(const uint8_t* data, size_t len, keel_test_domain_t* td) {
    (void)data; (void)td;
    return len > 0;
}

static void test_rt_manual_clock_test_domain_fuzz_bench() {
    keel_test_domain_t td;
    keel_test_domain_init(&td, 1337);
    g_timer_fired_count = 0;
    check(keel_manual_clock_schedule(&td.clock, 500, on_manual_timer, nullptr), "schedule timer");
    check(keel_manual_clock_advance(&td.clock, 400) == 0 && g_timer_fired_count == 0, "timer not fired early");
    check(keel_manual_clock_advance(&td.clock, 100) == 1 && g_timer_fired_count == 1, "timer fires at 500ns");

    char err[128];
    check(keel_test_domain_audit(&td, err, sizeof(err)), "clean TestDomain passes audit");
    td.live_objects = 1;
    check(!keel_test_domain_audit(&td, err, sizeof(err)), "leaked object fails TestDomain audit");

    int64_t samples[10] = {50, 10, 90, 20, 80, 30, 70, 40, 60, 100};
    auto bstats = keel_bench_compute_percentiles(samples, 10);
    check(bstats.p50_ns == 60 && bstats.p99_ns == 100 && keel_black_box_i64(42) == 42, "bench percentiles + black_box");

    uint64_t fail_iter = 0;
    check(keel_fuzz_run(99, 32, dummy_fuzz_target, &fail_iter), "fuzz runner passes 32 clean iterations");
}

int main() {
    test_issue12_runtime_core();
    test_issue13_chunk_abi_and_borrow_guard();
    test_issue14_sso_arc_utf8_vec_and_cycle();
    test_issue15_stackful_coro_and_task_mgr();

    test_rt_map_set_fixed_vec();
    test_rt_atomic_mutex_rwlock();
    test_rt_manual_clock_test_domain_fuzz_bench();
    if (g_failed == 0) {
        std::cout << "All keel runtime tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " runtime test(s) failed.\n";
    return 1;
}
