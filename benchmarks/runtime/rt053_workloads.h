#pragma once
#include "rt_sched_precise.h"
#include <stdio.h>
#include <stdlib.h>

#define SECOND UINT64_C(1000000000)
#define REQUIRE(x) do { if (!(x)) { fprintf(stderr, "%s:%d %s\n", __FILE__, __LINE__, #x); exit(1); } } while (0)
enum { HOGS = 10, ACTORS = HOGS + 1, MAX_SECONDS = 120 };

typedef struct {
    kova_tw_entry_t timer;
    atomic_uint *reclaimed;
    uint64_t scheduled, issued, resumed, fired;
    bool sent;
    int timer_error;
} event_t;

typedef struct {
    ws_worker_t *worker;
    keel_mpmc_chan_t *channel;
    event_t *events;
    unsigned rate, warmup, seconds;
    uint64_t start;
    atomic_uint reclaimed;
    unsigned armed;
} stream_t;

void generate(void *arg);
void report_stream(const stream_t *stream);
void workload(const char *name, unsigned rate, unsigned warmup, unsigned seconds);
