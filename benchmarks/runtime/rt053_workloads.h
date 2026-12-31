#pragma once
#include "rt_sched_precise.h"
#include "rt_latency.h"
#include <stdio.h>
#include <stdlib.h>

#define SECOND UINT64_C(1000000000)
#define REQUIRE(x) do { if (!(x)) { fprintf(stderr, "%s:%d %s\n", __FILE__, __LINE__, #x); exit(1); } } while (0)
enum { HOGS = 10, GROUPS = HOGS + 1, MAX_SECONDS = 120 };

typedef struct {
    uint64_t scheduled, issued, received, matched, settled, channel_return;
    uint64_t deadline, fired, timer_return;
    bool sent;
} event_t;

typedef struct {
    keel_mpmc_chan_t *channel;
    event_t *events;
    unsigned rate, warmup, seconds, timer_us;
    uint64_t start;
} stream_t;

void generate(void *arg);
void report_stream(const stream_t *stream);
void workload(const char *name, unsigned rate, unsigned warmup, unsigned seconds,
              unsigned workers, unsigned timer_us);
