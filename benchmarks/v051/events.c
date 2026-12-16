// The counter window excludes JSON formatting and all subsequent I/O.
#include "keel/runtime/rt_perf_counters.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

void bench_emit(int64_t kind, int64_t elapsed_ns, int64_t count, int64_t checksum) {
    keel_perf_counters_t snap;
    keel_perf_counters_snapshot(&snap);
    char data[2048];
    int n = keel_perf_counters_format_json(&snap, data, sizeof(data));
    if (n < 0 || (size_t)n >= sizeof(data)) abort();
    printf("{\"kind\":%" PRId64 ",\"elapsed_ns\":%" PRId64
           ",\"count\":%" PRId64 ",\"checksum\":%" PRId64 ",\"counters\":%s}\n",
           kind, elapsed_ns, count, checksum, data);
}
