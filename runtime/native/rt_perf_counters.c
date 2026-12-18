#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_perf_counters.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(__linux__)
#include <errno.h>
#include <linux/perf_event.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <unistd.h>
#endif

#if !defined(KEEL_WASM_MINIMAL)
/* Static storage for the native Kova counters. */
void* keel_perf_storage(void) {
    static KEEL_RT_ATOMIC(uint64_t) words[KEEL_PERF_EVENT_COUNT + 3];
    return words;
}

/* Separate from the original counter block and public snapshot ABI. */
enum { PERF_ARENA_COUNT, PERF_ARENA_SUM, PERF_ARENA_PEAK, PERF_ARENA_WORDS };
void* keel_perf_arena_storage(void) {
    static KEEL_RT_ATOMIC(uint64_t) words[PERF_ARENA_WORDS];
    return words;
}

/* Process-wide static atomic storage for std.mem.audit (zero heap allocation).
 * Words 0..7: general audit counters; words 8..11: ArenaStats
 * (peak_bytes, reset_count, alloc_count, bloat_warnings). */
enum { MEM_AUDIT_WORDS = 12 };
void* keel_mem_audit_storage(void) {
    static KEEL_RT_ATOMIC(uint64_t) words[MEM_AUDIT_WORDS];
    return words;
}

int keel_perf_counters_format_json(const keel_perf_counters_t* snap, char* out, size_t cap) {
#define KEEL_PERF_JSON_UNSIGNED(name) "\"" #name "\":%" PRIu64 ","
#define KEEL_PERF_JSON_VALUE(name) snap->name,
    return snprintf(out, cap, "{" KEEL_PERF_TOTALS(KEEL_PERF_JSON_UNSIGNED)
                    KEEL_PERF_PEAKS(KEEL_PERF_JSON_UNSIGNED)
                    "\"cold_err_live_final\":%" PRId64 ",\"heap_live_bytes_final\":%" PRId64
                    ",\"heap_live_handles_final\":%" PRId64 "}",
                    KEEL_PERF_TOTALS(KEEL_PERF_JSON_VALUE) KEEL_PERF_PEAKS(KEEL_PERF_JSON_VALUE)
                    snap->cold_err_live_final, snap->heap_live_bytes_final, snap->heap_live_handles_final);
#undef KEEL_PERF_JSON_VALUE
#undef KEEL_PERF_JSON_UNSIGNED
}

#if !defined(__wasm__)
#include "keel/runtime/rt_debug.h"
#include "rt_bench_native.h"

// The linker pulls these hooks only for an instrumented benchmark executable.
#if defined(__APPLE__) || defined(__linux__)
extern void keel_bench_native_start(void) __attribute__((weak));
extern void keel_bench_native_snapshot(keel_bench_native_snapshot_t* snapshot) __attribute__((weak));
extern int keel_bench_native_dump(FILE* file, const keel_bench_native_snapshot_t* snapshot) __attribute__((weak));
extern void keel_bench_profile_start(void) __attribute__((weak));
extern int keel_bench_profile_dump(FILE* file, const keel_debug_image_record_t* image) __attribute__((weak));
#endif

static const char* perf_pmu_reason;

static bool perf_write_image(FILE* output) {
    keel_debug_image_record_t images[KEEL_CRASH_MAX_IMAGES];
    const size_t count = keel_debug_snapshot_images(images, KEEL_CRASH_MAX_IMAGES);
    const keel_debug_image_record_t* main_image = NULL;
    bool ok = true;
    for (size_t i = 0; i < count; ++i) {
        if (!(images[i].flags & KEEL_DEBUG_IMAGE_MAIN)) continue;
        main_image = &images[i];
        const char* id = images[i].build_id;
        if (*id && id[strspn(id, "0123456789abcdefABCDEF")] == '\0') {
            ok = fprintf(output, ",\"build_id\":\"%s\"", id) >= 0;
        }
        break;
    }
#if defined(__APPLE__) || defined(__linux__)
    if (keel_bench_profile_dump) ok &= keel_bench_profile_dump(output, main_image) >= 0;
#else
    (void)main_image;
#endif
    return ok;
}

#if defined(__linux__)
static int perf_pmu_fd = -1;

static void perf_pmu_start(void) {
    struct perf_event_attr event = {
        .type = PERF_TYPE_HARDWARE,
        .size = sizeof(event),
        .config = PERF_COUNT_HW_INSTRUCTIONS,
        .read_format = PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING,
        .disabled = 1,
        .exclude_kernel = 1,
        .exclude_hv = 1,
    };
    perf_pmu_fd = (int)syscall(SYS_perf_event_open, &event, 0, -1, -1, PERF_FLAG_FD_CLOEXEC);
    if (perf_pmu_fd < 0) {
        perf_pmu_reason = errno == EACCES || errno == EPERM
            ? "perf_event_open permission denied" : "perf_event_open could not open instructions event";
    } else if (ioctl(perf_pmu_fd, PERF_EVENT_IOC_ENABLE, 0) < 0) {
        close(perf_pmu_fd);
        perf_pmu_fd = -1;
        perf_pmu_reason = "could not enable instructions event";
    }
}

static bool perf_pmu_stop(uint64_t* instructions) {
    if (perf_pmu_fd < 0) return false;
    struct { uint64_t count, enabled, running; } measurement;
    const int stopped = ioctl(perf_pmu_fd, PERF_EVENT_IOC_DISABLE, 0);
    const ssize_t size = read(perf_pmu_fd, &measurement, sizeof(measurement));
    close(perf_pmu_fd);
    perf_pmu_fd = -1;
    if (stopped != 0 || size != sizeof(measurement)) {
        perf_pmu_reason = "could not read instructions event";
        return false;
    }
    if (!measurement.running || measurement.running != measurement.enabled) {
        perf_pmu_reason = "instructions event did not run for the entire window";
        return false;
    }
    *instructions = measurement.count;
    perf_pmu_reason = "instructions event already read";
    return true;
}
#endif
#endif

int keel_perf_counters_dump_env(void) {
#if defined(__wasm__)
    return 0;
#else
    const char* path = getenv("KEEL_BENCH_COUNTERS_OUT");
    if (!path || !*path) return 0;

    keel_perf_counters_t snap;
    char json[1024];
#if defined(__linux__)
    uint64_t instructions;
    const bool measured = perf_pmu_stop(&instructions);
#endif
    keel_perf_counters_snapshot(&snap);
    const int length = keel_perf_counters_format_json(&snap, json, sizeof(json));
    if (length < 0 || (size_t)length >= sizeof(json)) return -1;

#if defined(__APPLE__) || defined(__linux__)
    keel_bench_native_snapshot_t native_snapshot;
    if (keel_bench_native_snapshot) keel_bench_native_snapshot(&native_snapshot);
#endif
    FILE* output = fopen(path, "w");
    if (!output) return -1;
    json[length - 1] = '\0';
    bool ok = fprintf(output, "{\"logical_counters\":%s", json) >= 0;
#if defined(__APPLE__) || defined(__linux__)
    if (keel_bench_native_snapshot && keel_bench_native_dump)
        ok &= keel_bench_native_dump(output, &native_snapshot) >= 0;
#endif
    ok &= fputc('}', output) != EOF;
    KEEL_RT_ATOMIC(uint64_t)* words = keel_perf_arena_storage();
    ok &= fprintf(output, ",\"arena_retirements\":{\"count\":%" PRIu64
                  ",\"used_bytes_total\":%" PRIu64 ",\"single_arena_peak_bytes\":%" PRIu64 "}",
                  keel_rt_atomic_load(&words[PERF_ARENA_COUNT], memory_order_relaxed),
                  keel_rt_atomic_load(&words[PERF_ARENA_SUM], memory_order_relaxed),
                  keel_rt_atomic_load(&words[PERF_ARENA_PEAK], memory_order_relaxed)) >= 0;
    ok &= perf_write_image(output);
#if defined(__linux__)
    if (measured) {
        ok &= fprintf(output, ",\"pmu\":{\"status\":\"ok\",\"instructions_retired\":%" PRIu64
                      ",\"scope\":\"main_thread_user_space\"}", instructions) >= 0;
    } else
#endif
    if (perf_pmu_reason) {
        ok &= fprintf(output, ",\"pmu\":{\"status\":\"unavailable\",\"reason\":\"%s\"}", perf_pmu_reason) >= 0;
    }
    ok &= fputs("}\n", output) >= 0;
    return fclose(output) == 0 && ok ? 0 : -1;
#endif
}

#if !defined(__wasm__)
static void perf_dump_at_exit(void) { (void)keel_perf_counters_dump_env(); }

void keel_perf_counters_start_from_env(void) {
    static bool started;
    const char* path = getenv("KEEL_BENCH_COUNTERS_OUT");
    if (started || !path || !*path || atexit(perf_dump_at_exit) != 0) return;
    started = true;
    keel_perf_counters_reset();
#if defined(__APPLE__) || defined(__linux__)
    if (keel_bench_native_start) keel_bench_native_start();
    if (keel_bench_profile_start) keel_bench_profile_start();
#endif
    const char* pmu = getenv("KEEL_BENCH_PMU");
    if (pmu && strcmp(pmu, "1") == 0) {
#if defined(__linux__)
        perf_pmu_start();
#else
        perf_pmu_reason = "thread hardware counters require Linux perf_event_open";
#endif
    }
}
#endif
#endif
