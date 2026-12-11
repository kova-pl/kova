// Function-boundary profiling of the benchmark entry thread.
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "keel/runtime/rt_debug.h"

#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#if defined(__linux__)
#include <linux/perf_event.h>
#include <sys/syscall.h>
#include <unistd.h>
#endif

extern uint64_t keel_bench_thread_native_calls(void) __attribute__((weak));

typedef struct {
    uintptr_t function;
    uint64_t cost;
    uint64_t calls;
} profile_site_t;

typedef enum { CPU, ALLOCS, HARDWARE } profile_metric_t;
enum { SITE_SLOTS = 8192, SITE_LIMIT = 32 };
static profile_site_t sites[SITE_SLOTS];
static _Thread_local bool recording;
static profile_metric_t metric;
static uint64_t dropped;
static const char* missing;
#if defined(__linux__)
static int event_fd = -1;
#endif

void keel_bench_profile_start(void) {
    const char* value = getenv("KEEL_BENCH_PROFILE");
    if (!value || !*value) return;
    recording = true;
    if (strcmp(value, "cpu") == 0) { metric = CPU; return; }
    if (strcmp(value, "allocs") == 0) {
        metric = ALLOCS;
        if (!keel_bench_thread_native_calls) missing = "native allocation hooks unavailable";
        return;
    }
    metric = HARDWARE;
#if defined(__linux__)
    const struct perf_event_attr event = {
        .size = sizeof(event),
        .type = PERF_TYPE_HARDWARE,
        .config = strcmp(value, "instructions") == 0 ? PERF_COUNT_HW_INSTRUCTIONS : PERF_COUNT_HW_CACHE_MISSES,
        .exclude_kernel = 1,
        .exclude_hv = 1,
        .read_format = PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING,
    };
    event_fd = (int)syscall(SYS_perf_event_open, &event, 0, -1, -1, PERF_FLAG_FD_CLOEXEC);
    if (event_fd < 0) missing = "perf_event_open could not open the requested hardware event";
#else
    missing = "hardware event attribution requires Linux perf_event_open";
#endif
}

static uint64_t read_cost(void) {
    if (missing) return 0;
    if (metric == CPU) {
        struct timespec now;
        if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &now) == 0) {
            return (uint64_t)now.tv_sec * UINT64_C(1000000000) + (uint64_t)now.tv_nsec;
        }
        missing = "thread CPU clock unavailable";
    } else if (metric == ALLOCS) {
        return keel_bench_thread_native_calls();
    }
#if defined(__linux__)
    else {
        struct { uint64_t value, enabled, running; } sample;
        if (read(event_fd, &sample, sizeof(sample)) == sizeof(sample) &&
            sample.enabled == sample.running) return sample.value;
        missing = "hardware event could not run continuously";
    }
#endif
    return 0;
}

uint64_t keel_bench_profile_enter(void) {
    return recording ? read_cost() + 1 : 0;
}

void keel_bench_profile_leave(const void* function, uint64_t start) {
    if (!recording || !start) return;
    const uint64_t end = read_cost();
    const uintptr_t address = (uintptr_t)function;
    size_t index = (address >> 2 ^ address >> 13) % SITE_SLOTS;
    for (size_t i = 0; i < SITE_SLOTS; ++i, index = (index + 1) % SITE_SLOTS) {
        profile_site_t* site = &sites[index];
        if (site->function && site->function != address) continue;
        site->function = address;
        ++site->calls;
        if (end >= start) site->cost += end - (start - 1);
        return;
    }
    ++dropped;
}

int keel_bench_profile_dump(FILE* file, const keel_debug_image_record_t* image) {
    // The ordinary counter report can also be used with a profile-linked program.
    if (!recording) return 0;
    recording = false;
#if defined(__linux__)
    if (event_fd >= 0) close(event_fd);
#endif
    bool ok = fprintf(file, ",\"profile\":{\"dropped\":%" PRIu64 ",\"missing\":\"%s\",\"sites\":[",
                      dropped, missing ? missing : "") >= 0;
    bool wrote = false;
    if (image) {
        for (size_t rank = 0; rank < SITE_LIMIT; ++rank) {
            profile_site_t* best = NULL;
            for (size_t i = 0; i < SITE_SLOTS; ++i) {
                profile_site_t* site = &sites[i];
                if (!site->calls || site->function < image->base_addr ||
                    site->function - image->base_addr >= image->size) continue;
                if (!best || site->cost > best->cost ||
                    (site->cost == best->cost && site->calls > best->calls)) best = site;
            }
            if (!best) break;
            ok &= fprintf(file, "%s{\"address\":%" PRIu64 ",\"cost\":%" PRIu64 ",\"calls\":%" PRIu64 "}",
                          wrote ? "," : "", (uint64_t)best->function - image->slide,
                          missing ? 0 : best->cost, best->calls) >= 0;
            best->calls = 0;
            wrote = true;
        }
    }
    return fputs("]}", file) >= 0 && ok ? 0 : -1;
}
