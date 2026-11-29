#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    int64_t kir_deserialize_us;
    int64_t llvm_lower_us;
    int64_t llvm_codegen_us;
    int64_t lld_link_us;
    int64_t cgu_total;
    int64_t cgu_hits;
    int64_t cgu_misses;
    int64_t kir_materialization_skipped;
    int64_t cache_stat_count;
    int64_t cache_sequential_bytes;
} keel_link_timings_t;

/* The result is owned by the calling thread. */
keel_link_timings_t* keel_host_last_link_timings(void);
int keel_host_take_kir_materialization_request(void);

void keel_backend_require_kir_materialization(void);
int64_t keel_backend_last_timing_us(int64_t which);

#ifdef __cplusplus
}
#endif
