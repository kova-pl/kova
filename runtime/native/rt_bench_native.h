#ifndef KEEL_RT_BENCH_NATIVE_H
#define KEEL_RT_BENCH_NATIVE_H

#include <stdint.h>
#include <stdio.h>

typedef struct keel_bench_native_snapshot {
    uint64_t malloc_calls, calloc_calls, realloc_calls, free_calls;
    uint64_t peak_bytes, live_bytes, dropped;
} keel_bench_native_snapshot_t;

void keel_bench_native_snapshot(keel_bench_native_snapshot_t* snapshot);
int keel_bench_native_dump(FILE* file, const keel_bench_native_snapshot_t* snapshot);

#endif
