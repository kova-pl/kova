#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// Deterministic local ManualClock with timer wakeups
typedef struct {
    int64_t fire_at_ns;
    void (*cb)(void* ctx);
    void* ctx;
    bool fired;
} keel_timer_entry_t;

typedef struct {
    int64_t now_ns;
    keel_timer_entry_t timers[64];
    size_t timer_count;
} keel_manual_clock_t;

void keel_manual_clock_init(keel_manual_clock_t* clk, int64_t start_ns);
int64_t keel_manual_clock_now(const keel_manual_clock_t* clk);
bool keel_manual_clock_schedule(keel_manual_clock_t* clk, int64_t delay_ns, void (*cb)(void*), void* ctx);
size_t keel_manual_clock_advance(keel_manual_clock_t* clk, int64_t delta_ns);

// TestDomain: deterministic PRNG + post-test resource leak audit
typedef struct {
    uint64_t seed;
    uint64_t rng_state;
    int64_t live_objects;
    int64_t open_handles;
    int64_t active_tasks;
    keel_manual_clock_t clock;
} keel_test_domain_t;

void keel_test_domain_init(keel_test_domain_t* td, uint64_t seed);
uint64_t keel_test_domain_rng_next(keel_test_domain_t* td);
bool keel_test_domain_audit(const keel_test_domain_t* td, char* err_buf, size_t err_cap);

// Benchmark percentiles & optimization barrier
typedef struct {
    uint64_t iterations;
    int64_t p50_ns;
    int64_t p99_ns;
    int64_t p999_ns;
} keel_bench_stats_t;

int64_t keel_black_box_i64(int64_t v);
keel_bench_stats_t keel_bench_compute_percentiles(int64_t* samples_ns, size_t count);

// Coverage/seed-guided fuzzing harness with per-iteration reset
typedef bool (*keel_fuzz_target_fn)(const uint8_t* data, size_t len, keel_test_domain_t* td);
bool keel_fuzz_run(uint64_t seed, size_t iterations, keel_fuzz_target_fn fn, uint64_t* failing_iter);

#ifdef __cplusplus
}
#endif
