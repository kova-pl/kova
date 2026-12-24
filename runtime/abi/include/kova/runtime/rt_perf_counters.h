#pragma once

#if !defined(KEEL_WASM_MINIMAL)

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Slots 8 and 9 are reserved. Keep their ABI names and positions. */
#define KEEL_PERF_EVENT_TOTALS(X) \
    X(evacuate_calls) \
    X(evacuate_bytes) \
    X(chunk_acquires) \
    X(chunk_slow_path_growth) \
    X(chunk_slow_path_oversized) \
    X(island_creates) \
    X(island_freezes) \
    X(island_adopts) \
    X(local_gc_collections) \
    X(local_gc_reclaimed_objects) \
    X(cold_err_allocs_total) \
    X(stackless_suspends) \
    X(stackless_fallbacks)

#define KEEL_PERF_PEAKS(X) X(stackless_frame_bytes_peak)
#define KEEL_PERF_TOTALS(X) KEEL_PERF_EVENT_TOTALS(X) X(heap_alloc_total)
#define KEEL_PERF_FINAL_VALUES(X) \
    X(cold_err_live_final) \
    X(heap_live_bytes_final) \
    X(heap_live_handles_final)

typedef struct {
#define KEEL_PERF_FIELD(name) uint64_t name;
    /* Since reset (or process startup with KEEL_BENCH_COUNTERS_OUT set). */
    KEEL_PERF_TOTALS(KEEL_PERF_FIELD)
    /* Maximum requested size of a successfully allocated async frame. */
    KEEL_PERF_PEAKS(KEEL_PERF_FIELD)
#undef KEEL_PERF_FIELD
#define KEEL_PERF_FIELD(name) int64_t name;
    /* Absolute live values at snapshot time. */
    KEEL_PERF_FINAL_VALUES(KEEL_PERF_FIELD)
#undef KEEL_PERF_FIELD
} keel_perf_counters_t;

/* Start a fresh collection window at a quiescent boundary. Take the final
 * snapshot after all workers under measurement have finished. */
void keel_perf_counters_reset(void);
void keel_perf_counters_snapshot(keel_perf_counters_t* out);
/* snprintf semantics: returns required length, excluding the terminator. */
int keel_perf_counters_format_json(const keel_perf_counters_t* snap, char* out, size_t cap);
/* Write a snapshot if KEEL_BENCH_COUNTERS_OUT is set. Returns -1 on I/O error. */
int keel_perf_counters_dump_env(void);
/* Full native runtime startup enables counters for instrumented fixtures. */
void keel_perf_counters_start_from_env(void);

/* Runtime instrumentation. */
typedef enum {
#define KEEL_PERF_EVENT(name) KEEL_PERF_##name,
    KEEL_PERF_EVENT_TOTALS(KEEL_PERF_EVENT)
#undef KEEL_PERF_EVENT
    KEEL_PERF_EVENT_COUNT
} keel_perf_event_t;

void keel_perf_count(keel_perf_event_t event, uint64_t amount);
void keel_perf_record_frame_size(size_t bytes);
void* keel_mem_audit_storage(void);
int64_t keel_mem_arena_bloat_threshold(void);
bool keel_mem_arena_tracking_active(void);
void keel_mem_arena_record_peak(uint64_t peak_bytes);
void keel_mem_arena_record_reset(void);
void keel_mem_arena_record_allocs(uint64_t count);
void keel_mem_arena_check_bloat(const char* label, uint64_t peak_bytes, uint64_t reset_count, uint64_t alloc_count);
void keel_mem_arena_bloat_suppress_current_process(void);

#ifdef __cplusplus
}
#endif

#endif
