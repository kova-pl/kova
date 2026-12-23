/* verify_cmd: python3 -B scripts/audit_std_raii_ratchet.py && python3 -B -m unittest -v tests/tooling/test_std_raii_ratchet.py tests/tooling/test_with_capability_corpus.py && cc -std=c11 -fsyntax-only -Iruntime/abi/include -Iruntime/native runtime/native/rt_core_pal.c && git diff --check */
#pragma once

#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_coro.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_EPHEMERAL_PROBE_FIELDS 16u
#define KEEL_EPHEMERAL_PROBE_HITS 1024u
typedef struct {
    uint64_t mono_ns;
    uint32_t count;
    uint32_t reserved;
    int64_t values[KEEL_EPHEMERAL_PROBE_FIELDS];
} keel_ephemeral_probe_hit_t;
void keel_rt_ephemeral_probe_hit(const int64_t* values, uint32_t count, uint32_t limit);

// Deterministic local ManualClock with timer wakeups
typedef struct {
    int64_t fire_at_ns;
    void (*cb)(void* ctx);
    void* ctx;
    bool fired;
    uint64_t id;
} keel_timer_entry_t;

typedef struct {
    int64_t now_ns;
    keel_timer_entry_t timers[64];
    size_t timer_count;
    uint64_t next_timer_id;
    bool advancing;
} keel_manual_clock_t;

void keel_manual_clock_init(keel_manual_clock_t* clk, int64_t start_ns);
int64_t keel_manual_clock_now(const keel_manual_clock_t* clk);
bool keel_manual_clock_schedule(keel_manual_clock_t* clk, int64_t delay_ns, void (*cb)(void*), void* ctx);
/* Zero indicates failure. Cancel by ID before the timer is removed for firing. */
uint64_t keel_manual_clock_schedule_timer(keel_manual_clock_t* clk, int64_t delay_ns,
                                          void (*cb)(void*), void* ctx);
bool keel_manual_clock_cancel(keel_manual_clock_t* clk, uint64_t timer_id);
/* The clock is single-driver. Callbacks can schedule or cancel timers. Equal
 * deadlines run in registration order, with the clock at the firing deadline. */
size_t keel_manual_clock_advance(keel_manual_clock_t* clk, int64_t delta_ns);

// TestDomain: deterministic PRNG + post-test resource leak audit
typedef struct {
    uint64_t seed;
    uint64_t rng_state;
    int64_t live_objects;
    int64_t open_handles;
    int64_t active_tasks;
    keel_manual_clock_t clock;
    keel_domain_t domain;
    size_t live_allocations;
    size_t allocated_bytes;
    keel_ws_sched_t* scheduler;
    /* Frame domain bound by keel_std_test_domain_create, restored on destroy. */
    keel_domain_t* prev_domain;
} keel_test_domain_t;

void keel_test_domain_init(keel_test_domain_t* td, uint64_t seed);
uint64_t keel_test_domain_rng_next(keel_test_domain_t* td);
/* The test domain must outlive the allocator and its allocations. */
keel_allocator_t keel_test_domain_allocator(keel_test_domain_t* td);
/* Borrow the scheduler while auditing, or detach it by passing NULL. Audit
 * after quiescence and before resetting the domain budget. */
void keel_test_domain_watch_scheduler(keel_test_domain_t* td, keel_ws_sched_t* scheduler);
bool keel_test_domain_audit(const keel_test_domain_t* td, char* err_buf, size_t err_cap);

#if !defined(KEEL_WASM_MINIMAL)
#define KEEL_ALLOC_TRACK_CAP 4096
#define KEEL_ALLOC_TRACK_MAX_PCS 4

typedef enum {
    KEEL_ALLOC_TRACK_CHUNK = 1u << 0,
    KEEL_ALLOC_TRACK_ISLAND = 1u << 1,
    KEEL_ALLOC_TRACK_IOBUF = 1u << 2,
    KEEL_ALLOC_TRACK_COLD_ERR = 1u << 3,
    KEEL_ALLOC_TRACK_HEAP = 1u << 4,
    KEEL_ALLOC_TRACK_PIN = 1u << 5,
    KEEL_ALLOC_TRACK_ALL = (1u << 6) - 1,
} keel_alloc_track_cat_t;

typedef struct {
    uint64_t resource_id;
    uint32_t generation;
    uint32_t category;
    size_t bytes;
    uint64_t owner_task;
    uint64_t create_owner_task;
    uintptr_t create_site_pcs[KEEL_ALLOC_TRACK_MAX_PCS];
} keel_alloc_track_entry_t;

typedef struct {
    uint32_t enabled_mask;
    size_t live_count;
    size_t transferred_count;
    uint64_t unattributed_count;
} keel_alloc_track_summary_t;

/* Inject one failure into the next cold-error cell allocation after
 * `fail_after_allocs` successful attempts. A negative value disarms. */
void keel_cold_err_test_fail_alloc(int64_t fail_after_allocs);
int64_t keel_cold_err_test_alloc_failures(void);

#if !defined(__wasm__)
/* Number of outstanding breaker admissions in the current task or thread. */
uint64_t keel_task_causal_test_admission_count(void);
#endif

/* A thread-local capture window. Enable selects one category or "all".
 * Disable stops new captures. Existing entries still follow release/transfer.
 * Reset discards all entries and dropped records, retaining the category mask. */
bool keel_alloc_track_enable(const char* category);
void keel_alloc_track_start_from_env(void);
void keel_alloc_track_disable(void);
void keel_alloc_track_reset(void);
void keel_alloc_track_record(uint64_t resource_id, uint32_t generation, uint32_t category,
                             size_t bytes, uint64_t owner_task);
void keel_alloc_track_release(uint64_t resource_id, uint32_t generation);
void keel_alloc_track_transfer(uint64_t resource_id, uint32_t generation, uint64_t new_owner_task);
/* Runtime resources use their live address and category as the lookup key.
 * Record attributes them to the current execution domain. Transfer updates
 * the task owner without losing the creation domain or site. Release and
 * transfer can run from another domain, including after capture is disabled. */
void keel_alloc_track_domain_record(const void* resource, uint32_t category, size_t bytes);
void keel_alloc_track_domain_release(const void* resource, uint32_t category);
void keel_alloc_track_domain_transfer(const void* resource, uint32_t category);
/* Returns the number copied. The summary counts all entries, even when cap is
 * smaller. A resource whose current owner differs from its creator has been
 * transferred and is still live under its current owner. */
size_t keel_alloc_track_snapshot(keel_alloc_track_summary_t* out,
                                keel_alloc_track_entry_t* entries, size_t cap);
/* Audit after quiescence. Returns the required length excluding the NUL, even
 * when the buffer is absent or too small. Sites belong to td's allocator or
 * executions bound to its domain. Task ownership changes preserve attribution. */
size_t keel_test_domain_audit_json(const keel_test_domain_t* td, char* out, size_t cap);

/* Scalar C ABI used by std.testing. Zero indicates a failed constructor.
 * The domain clock handle is borrowed until its TestDomain is destroyed. */
int64_t keel_std_test_domain_create(uint64_t seed);
void keel_std_test_domain_destroy(int64_t domain);
uint64_t keel_std_test_domain_rng_next(int64_t domain);
int32_t keel_std_test_domain_audit(int64_t domain);
const char* keel_std_test_domain_audit_json(int64_t domain);
int32_t keel_std_test_domain_track_alloc(const char* category);
void keel_std_test_domain_stop_tracking(void);
int64_t keel_std_test_domain_clock(int64_t domain);
int64_t keel_std_test_domain_clock_create(int64_t start_ns);
void keel_std_test_domain_clock_destroy(int64_t clock);
int64_t keel_std_test_domain_clock_now(int64_t clock);
int64_t keel_std_test_domain_clock_advance(int64_t clock, int64_t delta_ns);
uint64_t keel_std_test_domain_clock_schedule(int64_t clock, int64_t delay_ns);
uint64_t keel_std_test_domain_clock_schedule_callback(int64_t clock, int64_t delay_ns,
                                                      void (*on_fire)(void*));
int32_t keel_std_test_domain_clock_cancel(int64_t clock, uint64_t timer);
#endif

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
