#include "keel/runtime/rt_obs_stub.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <iostream>
#include <numeric>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace {

struct FakeClock {
    std::atomic<uint64_t> now_ns{1'000'000'000ULL};
    static uint64_t read(void* ctx) {
        return static_cast<FakeClock*>(ctx)->now_ns.load(std::memory_order_relaxed);
    }
};

keel_obs_config_t make_config(FakeClock* clk, uint32_t workers, uint32_t ring_cap,
                              uint32_t attempts, uint32_t page_units) {
    keel_obs_config_t cfg{};
    for (size_t i = 0; i < KEEL_OBS_BUILD_ID_BYTES; ++i) {
        cfg.auth.build_id[i] = static_cast<uint8_t>(0x10 + i);
        cfg.auth.token[i] = static_cast<uint8_t>(0x80 + i);
    }
    cfg.pool_bytes = 1024 * 1024;
    cfg.worker_count = workers;
    cfg.ring_capacity = ring_cap;
    cfg.attempts_per_worker = attempts;
    cfg.page_units_per_worker = page_units;
    cfg.probe_units = 16;
    cfg.soft_pressure = 2;
    cfg.hard_pressure = 4;
    cfg.max_ttl_ns = 60'000'000'000ULL;
    cfg.budget_window_ns = 1'000'000ULL;
    cfg.cooldown_ns = 5'000'000'000ULL;
    cfg.probe_window_ns = 100'000'000ULL;
    cfg.clock = clk ? &FakeClock::read : nullptr;
    cfg.clock_ctx = clk;
    return cfg;
}

// Predicate: field[0] > imm (3 instructions: LOAD_FIELD r0, 0; CONST_I64 r1, imm; GT r2, r0, r1; RET r2 -> 4 insns)
uint32_t fill_gt_plan(keel_obs_open_req_t& req, int64_t threshold) {
    req.count = 4;
    req.plan[0] = {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 0, 0};
    req.plan[1] = {KEEL_OBS_PRED_CONST_I64, 1, 0, 0, 0, threshold};
    req.plan[2] = {KEEL_OBS_PRED_GT, 2, 0, 1, 0, 0};
    req.plan[3] = {KEEL_OBS_PRED_RET, 0, 2, 0, 0, 0};
    return offsetof(keel_obs_open_req_t, plan) + req.count * sizeof(req.plan[0]);
}

struct DistStats {
    double p50_ns = 0.0;
    double p99_ns = 0.0;
    double p999_ns = 0.0;
    double mean_ns = 0.0;
    double timer_overhead_ns = 0.0;
};

double measure_timer_overhead_ns() {
    constexpr int N = 2000;
    auto t0 = std::chrono::steady_clock::now();
    volatile int64_t sink = 0;
    for (int i = 0; i < N; ++i) {
        auto now = std::chrono::steady_clock::now();
        sink = sink + now.time_since_epoch().count();
    }
    auto t1 = std::chrono::steady_clock::now();
    (void)sink;
    return std::chrono::duration<double, std::nano>(t1 - t0).count() / N;
}

long read_self_rss_kb() {
    std::ifstream in("/proc/self/status");
    std::string line;
    while (std::getline(in, line)) {
        if (line.rfind("VmRSS:", 0) == 0) {
            std::istringstream iss(line.substr(6));
            long kb = 0;
            iss >> kb;
            return kb;
        }
    }
    return -1;
}

template <typename Fn>
DistStats bench_batches(int samples, int batch_ops, double timer_ovh, Fn&& fn) {
    // Warmup
    for (int w = 0; w < 4; ++w) fn(batch_ops);
    std::vector<double> per_op(samples, 0.0);
    for (int s = 0; s < samples; ++s) {
        auto t0 = std::chrono::steady_clock::now();
        fn(batch_ops);
        auto t1 = std::chrono::steady_clock::now();
        double total_ns = std::chrono::duration<double, std::nano>(t1 - t0).count();
        per_op[s] = total_ns / static_cast<double>(batch_ops);
    }
    std::sort(per_op.begin(), per_op.end());
    auto pct = [&](double q) {
        size_t idx = static_cast<size_t>(q * (per_op.size() - 1));
        return per_op[idx];
    };
    double sum = std::accumulate(per_op.begin(), per_op.end(), 0.0);
    return {pct(0.50), pct(0.99), pct(0.999), sum / per_op.size(), timer_ovh};
}

}  // namespace

int main() {
    const double timer_ovh = measure_timer_overhead_ns();
    constexpr int kSamples = 40;
    constexpr int kBatch = 1024;

    // 1. Disabled fast-path vs 100% miss vs 100% hit vs ring full vs budget exhausted
    FakeClock clk;
    auto cfg = make_config(&clk, 4, 64, 200000, 8192);
    keel_obs_stub_t* stub = keel_obs_init(&cfg);
    if (!stub) return 2;

    keel_obs_event_rec_t ev{};
    ev.entity_id = 42;
    ev.generation = 1;
    ev.site_id = KEEL_OBS_TASK_SUSPEND;
    ev.fields[0] = 50;
    ev.fields[1] = 7;
    ev.fields[2] = 999999;  // sensitive slot 2

    uint64_t disabled_inactive = 0;
    auto st_disabled = bench_batches(kSamples, kBatch, timer_ovh, [&](int n) {
        for (int i = 0; i < n; ++i) {
            if (keel_obs_emit(stub, 0, ev) == KEEL_OBS_EMIT_INACTIVE) ++disabled_inactive;
        }
    });

    // Open lease with threshold 100 -> ev.fields[0]=50 is 100% miss
    keel_obs_payload_t payload{};
    payload.open.auth = cfg.auth;
    payload.open.idempotency_key[0] = 1;
    payload.open.ttl_ns = 30'000'000'000ULL;
    payload.open.site_id = KEEL_OBS_TASK_SUSPEND;
    uint32_t len = fill_gt_plan(payload.open, 100);
    if (keel_obs_request(stub, KEEL_OBS_OP_OPEN_LEASE, &payload, &len) != KEEL_OBS_OK) return 3;
    uint64_t lease1 = payload.lease.lease_id;
    uint64_t orig_expires = payload.lease.expires_mono_ns;

    uint64_t miss_filtered = 0;
    auto st_miss = bench_batches(kSamples, kBatch, timer_ovh, [&](int n) {
        for (int i = 0; i < n; ++i) {
            if (keel_obs_emit(stub, 0, ev) == KEEL_OBS_EMIT_FILTERED) ++miss_filtered;
        }
    });

    // Duplicate open check (same idempotency key after advancing clock by 5ms must NOT extend expires!)
    clk.now_ns.fetch_add(5'000'000ULL);
    keel_obs_payload_t dup_payload{};
    dup_payload.open.auth = cfg.auth;
    dup_payload.open.idempotency_key[0] = 1;
    dup_payload.open.ttl_ns = 30'000'000'000ULL;
    dup_payload.open.site_id = KEEL_OBS_TASK_SUSPEND;
    uint32_t dup_len = fill_gt_plan(dup_payload.open, 100);
    auto dup_status = keel_obs_request(stub, KEEL_OBS_OP_OPEN_LEASE, &dup_payload, &dup_len);
    bool dup_replayed_same_ttl = (dup_status == KEEL_OBS_OK &&
                                  dup_payload.lease.lease_id == lease1 &&
                                  dup_payload.lease.expires_mono_ns == orig_expires);

    // Distinct key while lease1 active -> DENIED
    dup_payload.open.idempotency_key[0] = 2;
    dup_len = fill_gt_plan(dup_payload.open, 100);
    bool second_lease_denied = (keel_obs_request(stub, KEEL_OBS_OP_OPEN_LEASE, &dup_payload, &dup_len) == KEEL_OBS_DENIED);

    // 100% hit with continuous drain so ring doesn't fill
    ev.fields[0] = 250;
    uint64_t hit_recorded = 0;
    uint64_t hit_polled = 0;
    bool sensitive_slot2_zeroed = true;
    auto st_hit = bench_batches(kSamples, 32, timer_ovh, [&](int n) {
        for (int i = 0; i < n; ++i) {
            if (keel_obs_emit(stub, 1, ev) == KEEL_OBS_EMIT_RECORDED) ++hit_recorded;
        }
        keel_obs_payload_t poll_p{};
        poll_p.poll = {cfg.auth, lease1, 1, 16};
        uint32_t plen = sizeof(poll_p.poll);
        while (keel_obs_request(stub, KEEL_OBS_OP_POLL_RING, &poll_p, &plen) == KEEL_OBS_OK ||
               poll_p.page.count > 0) {
            for (uint32_t r = 0; r < poll_p.page.count; ++r) {
                if (poll_p.page.records[r].fields[2] != 0) sensitive_slot2_zeroed = false;
            }
            hit_polled += poll_p.page.count;
            if (poll_p.page.count < 16) break;
            poll_p.poll = {cfg.auth, lease1, 1, 16};
            plen = sizeof(poll_p.poll);
        }
    });

    // Ring full / collector stalled on worker 2 (ring_capacity = 64)
    uint64_t ring_dropped = 0;
    auto st_ring_full = bench_batches(kSamples, kBatch, timer_ovh, [&](int n) {
        for (int i = 0; i < n; ++i) {
            if (keel_obs_emit(stub, 2, ev) == KEEL_OBS_EMIT_DROPPED) ++ring_dropped;
        }
    });
    keel_obs_payload_t stalled_poll{};
    stalled_poll.poll = {cfg.auth, lease1, 2, 16};
    uint32_t slen = sizeof(stalled_poll.poll);
    auto stalled_status = keel_obs_request(stub, KEEL_OBS_OP_POLL_RING, &stalled_poll, &slen);
    bool collector_stalled_partial = (stalled_status == KEEL_OBS_PARTIAL && stalled_poll.page.dropped > 0);

    // Close lease1 and test small-attempt budget exhaustion
    keel_obs_payload_t close_p{};
    close_p.close = {cfg.auth, lease1};
    uint32_t clen = sizeof(close_p.close);
    (void)keel_obs_request(stub, KEEL_OBS_OP_CLOSE_LEASE, &close_p, &clen);
    keel_obs_destroy(stub);

    // Budget exhaustion benchmark (attempts_per_worker = 32)
    FakeClock clk2;
    auto cfg_tight = make_config(&clk2, 4, 64, 32, 128);
    keel_obs_stub_t* stub_tight = keel_obs_init(&cfg_tight);
    keel_obs_payload_t open2{};
    open2.open.auth = cfg_tight.auth;
    open2.open.idempotency_key[0] = 9;
    open2.open.ttl_ns = 30'000'000'000ULL;
    open2.open.site_id = KEEL_OBS_TASK_SUSPEND;
    uint32_t open2_len = fill_gt_plan(open2.open, 100);
    (void)keel_obs_request(stub_tight, KEEL_OBS_OP_OPEN_LEASE, &open2, &open2_len);

    uint64_t throttled_cnt = 0;
    auto st_exhausted = bench_batches(kSamples, kBatch, timer_ovh, [&](int n) {
        for (int i = 0; i < n; ++i) {
            if (keel_obs_emit(stub_tight, 0, ev) == KEEL_OBS_EMIT_THROTTLED) ++throttled_cnt;
        }
    });

    // TTL expiry & health reclaim check
    clk2.now_ns.fetch_add(31'000'000'000ULL);
    auto post_ttl_emit = keel_obs_emit(stub_tight, 1, ev);
    auto breaker_after_reclaim = keel_obs_health(stub_tight, 0);
    bool ttl_retired_ok = (post_ttl_emit == KEEL_OBS_EMIT_INACTIVE && breaker_after_reclaim == KEEL_OBS_CLOSED);

    // Security checks: sensitive slot 2 & ISOLATE_FAULT slot 1 + malformed bytecode
    clk2.now_ns.fetch_add(10'000'000ULL);
    keel_obs_payload_t bad_sens{};
    bad_sens.open.auth = cfg_tight.auth;
    bad_sens.open.idempotency_key[0] = 21;
    bad_sens.open.ttl_ns = 5'000'000'000ULL;
    bad_sens.open.site_id = KEEL_OBS_TASK_SUSPEND;
    bad_sens.open.count = 2;
    bad_sens.open.plan[0] = {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 2, 0};  // slot 2 is sensitive!
    bad_sens.open.plan[1] = {KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0};
    uint32_t bslen = offsetof(keel_obs_open_req_t, plan) + 2 * sizeof(keel_obs_pred_insn_t);
    bool sens_slot2_rejected = (keel_obs_request(stub_tight, KEEL_OBS_OP_OPEN_LEASE, &bad_sens, &bslen) == KEEL_OBS_BAD_REQUEST);

    bad_sens.open.idempotency_key[0] = 22;
    bad_sens.open.site_id = KEEL_OBS_ISOLATE_FAULT;  // masks slot 1 & 2 (mask=6)
    bad_sens.open.count = 2;
    bad_sens.open.plan[0] = {KEEL_OBS_PRED_LOAD_FIELD, 0, 0, 0, 1, 0};
    bad_sens.open.plan[1] = {KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0};
    bslen = offsetof(keel_obs_open_req_t, plan) + 2 * sizeof(keel_obs_pred_insn_t);
    bool isolate_slot1_rejected = (keel_obs_request(stub_tight, KEEL_OBS_OP_OPEN_LEASE, &bad_sens, &bslen) == KEEL_OBS_BAD_REQUEST);

    // Malformed bytecode: uninitialized src0, early RET, count=33
    keel_obs_pred_insn_t uninit_plan[2] = {
        {KEEL_OBS_PRED_EQ, 1, 0, 0, 0, 0},
        {KEEL_OBS_PRED_RET, 0, 1, 0, 0, 0},
    };
    keel_obs_pred_insn_t early_ret[2] = {
        {KEEL_OBS_PRED_RET, 0, 0, 0, 0, 0},
        {KEEL_OBS_PRED_NOP, 0, 0, 0, 0, 0},
    };
    bool malformed_rejected = !keel_obs_pred_verify(uninit_plan, 2, 7, 4) &&
                              !keel_obs_pred_verify(early_ret, 2, 7, 4) &&
                              !keel_obs_pred_verify(uninit_plan, 33, 7, 4);
    keel_obs_destroy(stub_tight);

    // Concurrent 4-worker emit benchmark
    FakeClock clk3;
    auto cfg_conc = make_config(&clk3, 4, 256, 500000, 16384);
    keel_obs_stub_t* stub_conc = keel_obs_init(&cfg_conc);
    keel_obs_payload_t open3{};
    open3.open.auth = cfg_conc.auth;
    open3.open.idempotency_key[0] = 33;
    open3.open.ttl_ns = 30'000'000'000ULL;
    open3.open.site_id = KEEL_OBS_TASK_SUSPEND;
    uint32_t open3_len = fill_gt_plan(open3.open, 100);
    (void)keel_obs_request(stub_conc, KEEL_OBS_OP_OPEN_LEASE, &open3, &open3_len);

    std::atomic<uint64_t> conc_recorded{0};
    std::atomic<uint64_t> conc_dropped{0};
    auto t_conc0 = std::chrono::steady_clock::now();
    std::vector<std::thread> threads;
    for (uint32_t w = 0; w < 4; ++w) {
        threads.emplace_back([&, w]() {
            keel_obs_event_rec_t local_ev = ev;
            local_ev.fields[0] = 200;
            for (int i = 0; i < 4096; ++i) {
                auto r = keel_obs_emit(stub_conc, w, local_ev);
                if (r == KEEL_OBS_EMIT_RECORDED) conc_recorded.fetch_add(1, std::memory_order_relaxed);
                else if (r == KEEL_OBS_EMIT_DROPPED) conc_dropped.fetch_add(1, std::memory_order_relaxed);
            }
        });
    }
    for (auto& th : threads) th.join();
    auto t_conc1 = std::chrono::steady_clock::now();
    double conc_ns_per_worker_op =
        std::chrono::duration<double, std::nano>(t_conc1 - t_conc0).count() / 4096.0;
    long rss_kb = read_self_rss_kb();
    keel_obs_destroy(stub_conc);

    std::printf("{\n");
    std::printf("  \"schema\": \"kov.obs-capture.c1-run.v1\",\n");
    std::printf("  \"timer_overhead_ns\": %.3f,\n", timer_ovh);
    std::printf("  \"process_rss_kb\": %ld,\n", rss_kb);
    std::printf("  \"paired_latency_ns_per_op\": {\n");
    std::printf("    \"disabled\": {\"p50\": %.3f, \"p99\": %.3f, \"p999\": %.3f, \"mean\": %.3f},\n",
                st_disabled.p50_ns, st_disabled.p99_ns, st_disabled.p999_ns, st_disabled.mean_ns);
    std::printf("    \"miss_100pct\": {\"p50\": %.3f, \"p99\": %.3f, \"p999\": %.3f, \"mean\": %.3f},\n",
                st_miss.p50_ns, st_miss.p99_ns, st_miss.p999_ns, st_miss.mean_ns);
    std::printf("    \"hit_100pct_with_poll\": {\"p50\": %.3f, \"p99\": %.3f, \"p999\": %.3f, \"mean\": %.3f},\n",
                st_hit.p50_ns, st_hit.p99_ns, st_hit.p999_ns, st_hit.mean_ns);
    std::printf("    \"ring_full_drop\": {\"p50\": %.3f, \"p99\": %.3f, \"p999\": %.3f, \"mean\": %.3f},\n",
                st_ring_full.p50_ns, st_ring_full.p99_ns, st_ring_full.p999_ns, st_ring_full.mean_ns);
    std::printf("    \"budget_exhausted\": {\"p50\": %.3f, \"p99\": %.3f, \"p999\": %.3f, \"mean\": %.3f},\n",
                st_exhausted.p50_ns, st_exhausted.p99_ns, st_exhausted.p999_ns, st_exhausted.mean_ns);
    std::printf("    \"concurrent_4w_wall_ns_per_iter\": %.3f\n", conc_ns_per_worker_op);
    std::printf("  },\n");
    std::printf("  \"counters\": {\n");
    std::printf("    \"disabled_inactive\": %llu,\n", static_cast<unsigned long long>(disabled_inactive));
    std::printf("    \"miss_evaluated_filtered\": %llu,\n", static_cast<unsigned long long>(miss_filtered));
    std::printf("    \"hit_published\": %llu,\n", static_cast<unsigned long long>(hit_polled));
    std::printf("    \"ring_full_dropped\": %llu,\n", static_cast<unsigned long long>(ring_dropped));
    std::printf("    \"budget_throttled\": %llu,\n", static_cast<unsigned long long>(throttled_cnt));
    std::printf("    \"concurrent_4w_recorded\": %llu,\n", static_cast<unsigned long long>(conc_recorded.load()));
    std::printf("    \"concurrent_4w_dropped\": %llu,\n", static_cast<unsigned long long>(conc_dropped.load()));
    std::printf("    \"wire_exported_remaining_attempts\": \"missing\"\n");
    std::printf("  },\n");
    std::printf("  \"verifications\": {\n");
    std::printf("    \"duplicate_open_replayed_without_ttl_extension\": %s,\n", dup_replayed_same_ttl ? "true" : "false");
    std::printf("    \"second_distinct_lease_denied\": %s,\n", second_lease_denied ? "true" : "false");
    std::printf("    \"sensitive_slot2_zeroed_in_ring\": %s,\n", sensitive_slot2_zeroed ? "true" : "false");
    std::printf("    \"sensitive_slot2_predicate_rejected\": %s,\n", sens_slot2_rejected ? "true" : "false");
    std::printf("    \"isolate_fault_slot1_rejected\": %s,\n", isolate_slot1_rejected ? "true" : "false");
    std::printf("    \"malformed_bytecode_rejected\": %s,\n", malformed_rejected ? "true" : "false");
    std::printf("    \"collector_stalled_returns_partial\": %s,\n", collector_stalled_partial ? "true" : "false");
    std::printf("    \"ttl_expiry_retires_and_reclaims\": %s\n", ttl_retired_ok ? "true" : "false");
    std::printf("  }\n");
    std::printf("}\n");
    return (dup_replayed_same_ttl && second_lease_denied && sensitive_slot2_zeroed &&
            sens_slot2_rejected && isolate_slot1_rejected && malformed_rejected &&
            collector_stalled_partial && ttl_retired_ok)
               ? 0
               : 1;
}
