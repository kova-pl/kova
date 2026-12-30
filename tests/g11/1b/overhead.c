/* Same local scheduler, continuation, work and number of yields in both
 * executables. Include ready/run/terminal costs. No timing assertion in CTest. */
#include "rt_execution_facts.h"
#include "rt_stackless_internal.h"
#include <stdio.h>
#include <stdlib.h>

extern int32_t kova_sl_local_step(keel_sl_sched_t*);
typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    uint64_t checksum;
    unsigned polls, bytes;
} Work;

static unsigned char buffer[65536];

static void resume(void* raw) {
    Work* work = raw;
    uint64_t sum = work->checksum;
    for (unsigned i = 0; i < work->bytes; ++i)
        sum = sum * 33 + buffer[i];
    work->checksum = sum;
    if (!--work->polls) {
        work->resume = NULL;
        return;
    }
#ifdef METERED
    if (!kova_sl_meter_checkpoint(1, 0, KOVA_CAP_YIELD)) abort();
#else
    if (!keel_sl_yield_arm()) abort();
#endif
}

static void* entry(void* arg) { return arg; }

int main(int argc, char** argv) {
    unsigned bytes = argc > 1 ? (unsigned)strtoul(argv[1], NULL, 10) : sizeof(buffer);
    if (bytes > sizeof(buffer)) return 1;
    unsigned polls = bytes ? 1024 : 100000;
    for (unsigned i = 0; i < sizeof(buffer); ++i) buffer[i] = (unsigned char)i;
    keel_sl_sched_t* sched = keel_sl_sched_create_local(1);
    if (!sched) abort();
    Work work = {resume, NULL, 1, polls, bytes};
    uint64_t start = keel_monotonic_now_ns();
#ifdef METERED
    KovaExecutionMeter m;
    kova_meter_init(&m, 99, 1, 0);
    if (kova_sl_spawn_metered(sched, (uintptr_t)entry, &work, NULL, false, &m)) abort();
#else
    if (keel_sl_sched_spawn(sched, entry, &work)) abort();
#endif
    for (unsigned i = 0; i < polls; ++i)
        if (kova_sl_local_step(sched) != 1) abort();
    uint64_t end = keel_monotonic_now_ns();
    keel_sl_sched_destroy(sched);
    if (work.polls || end <= start) abort();
    printf("%.3f %llu\n", (double)(end - start) / polls, (unsigned long long)work.checksum);
}
