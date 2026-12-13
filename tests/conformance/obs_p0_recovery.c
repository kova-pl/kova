#define _GNU_SOURCE
#include "../../runtime/native/flight_recorder.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_internal.h"

#include <assert.h>
#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>

enum { PREFIX_COUNT = 3, FIRST_SITE = 700 };

#if defined(__APPLE__)
/* The Linux writer and watchdog have no macOS PAL. Exercise their wire
 * format with a POSIX MAP_SHARED writer and the same read-only decoder. */
static keel_obs_shm_header_t* portable_mapping;

static void portable_write_fatal(uint32_t kind) {
    atomic_store_explicit(&portable_mapping->seqlock, 1, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
    portable_mapping->fatal_packet = (keel_obs_shm_fatal_v1_t){
        .valid = 1, .trap_kind = kind, .restart_gen = portable_mapping->restart_gen,
    };
    atomic_store_explicit(&portable_mapping->seqlock, 2, memory_order_release);
}

static void portable_abort(int sig) {
    portable_write_fatal(KEEL_OBS_TRAP_SIGABRT);
    if (raise(sig) != 0) _Exit(128 + sig);
}

static void portable_open(const char* path) {
    int fd = open(path, O_CREAT | O_EXCL | O_RDWR | O_CLOEXEC, 0600);
    assert(fd >= 0 && ftruncate(fd, KEEL_OBS_SHM_MIN_BYTES) == 0);
    portable_mapping = mmap(NULL, KEEL_OBS_SHM_MIN_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    assert(portable_mapping != MAP_FAILED && close(fd) == 0);
    portable_mapping->magic = KEEL_OBS_SHM_MAGIC;
    portable_mapping->version = 1;
    portable_mapping->restart_gen = 42;
    portable_mapping->capacity_slots = KEEL_OBS_SHM_EVENT_SLOTS;
    portable_mapping->recovery_class = KEEL_OBS_RECOVERY_POSTMORTEM_SHM;
    portable_mapping->boot.shm_mapped_bytes = KEEL_OBS_SHM_MIN_BYTES;
    for (uint64_t i = 0; i < PREFIX_COUNT; ++i) {
        keel_obs_shm_event64_t* event = &portable_mapping->ring[i];
        event->site_id = FIRST_SITE + (uint32_t)i;
        event->kind = KEEL_FLIGHT_ERR_BREADCRUMB;
        __atomic_store_n(&event->seq, i + 1, __ATOMIC_RELEASE);
    }
    atomic_store_explicit(&portable_mapping->write_cursor, PREFIX_COUNT, memory_order_release);
    struct sigaction action = {.sa_handler = portable_abort, .sa_flags = SA_RESETHAND};
    sigemptyset(&action.sa_mask);
    assert(sigaction(SIGABRT, &action, NULL) == 0);
}
#endif

static int read_recovery(const char* path, const char* fault) {
    size_t bytes;
    const keel_obs_shm_header_t* hdr = keel_flight_map_readonly(path, &bytes);
    if (!hdr) return 75;
    assert(atomic_load_explicit(&hdr->write_cursor, memory_order_acquire) == PREFIX_COUNT);
    for (uint64_t seq = 1; seq <= PREFIX_COUNT; ++seq) {
        keel_obs_shm_event64_t event;
        assert(keel_flight_read_event(hdr, seq, &event));
        assert(event.site_id == FIRST_SITE + seq - 1 && event.kind == KEEL_FLIGHT_ERR_BREADCRUMB);
    }
    keel_obs_shm_event64_t uncommitted;
    assert(!keel_flight_read_event(hdr, PREFIX_COUNT + 1, &uncommitted));

    keel_obs_shm_fatal_v1_t fatal;
    assert(keel_flight_read_fatal(hdr, &fatal));
#if defined(__linux__)
    if (strcmp(fault, "spin") == 0) {
        assert(!fatal.valid);
        const keel_flight_watchdog_t* watchdog = keel_flight_watchdog(hdr);
        assert(watchdog->magic == KEEL_FLIGHT_WATCHDOG_MAGIC);
        unsigned classification = atomic_load_explicit(&watchdog->carriers[0].watchdog_sample,
                                                        memory_order_acquire) & 7u;
        assert(munmap((void*)hdr, bytes) == 0);
        if (classification != 2 && classification != 3) return 75;
        printf("{\"committed_prefix\":%u,\"classification\":\"%s\"}\n", PREFIX_COUNT,
               classification == 2 ? "reactor_stall_over_5ms" : "host_cpu_throttled");
        return 0;
    }
    uint64_t cursor;
    uint32_t generation;
    assert(keel_obs_shm_oob_read_ro(path, &fatal, &cursor, &generation) == 0);
    assert(cursor == PREFIX_COUNT && generation == hdr->restart_gen && fatal.mono_ns != 0);
#endif
    const bool abort_signal = strcmp(fault, "abort") == 0;
    assert(fatal.valid && fatal.restart_gen == hdr->restart_gen);
    assert(fatal.trap_kind == (abort_signal ? KEEL_OBS_TRAP_SIGABRT : KEEL_OBS_TRAP_ARITH_OVERFLOW));
    assert(munmap((void*)hdr, bytes) == 0);
    printf("{\"committed_prefix\":%u,\"fatal\":\"%s\",\"trap_kind\":%u}\n", PREFIX_COUNT,
           abort_signal ? "SIGABRT" : "ArithmeticOverflow", fatal.trap_kind);
    return 0;
}

int main(int argc, char** argv) {
    assert(argc == 4);
    const char* mode = argv[1];
    const char* path = argv[2];
    if (strcmp(mode, "read") == 0) return read_recovery(path, argv[3]);
    const struct rlimit no_core = {0, 0};
    assert(setrlimit(RLIMIT_CORE, &no_core) == 0);

#if defined(__linux__)
    if (strcmp(mode, "enospc") == 0) {
        keel_obs_shm_oob_handle_t handle;
        assert(keel_obs_shm_oob_open(&handle, argv[3], path, 0, 42, 1) == 0);
        assert(!handle.is_shared_file && handle.fd == -1);
        assert(handle.recovery_class == KEEL_OBS_RECOVERY_RUNNING_SNAPSHOT);
        assert(handle.hdr->boot.recovery_class == KEEL_OBS_RECOVERY_RUNNING_SNAPSHOT);
        keel_obs_record_err_propagation(FIRST_SITE);
        keel_obs_shm_event64_t event;
        assert(keel_flight_read_event(handle.hdr, 1, &event) && event.site_id == FIRST_SITE);
        size_t bytes;
        assert(!keel_flight_map_readonly(path, &bytes) && access(path, F_OK) == -1 && errno == ENOENT);
        keel_obs_shm_oob_close(&handle);
        puts("{\"recovery_class\":\"running_snapshot\",\"committed_prefix\":1}");
        return 0;
    }
    for (uint32_t i = 0; i < PREFIX_COUNT; ++i) keel_obs_record_err_propagation(FIRST_SITE + i);
    if (strcmp(mode, "spin") == 0) {
        keel_flight_carrier_state_t* state;
        keel_carrier_heartbeat_128b_t* heartbeat = keel_obs_flight_attach(&state);
        assert(heartbeat);
        atomic_store_explicit(&state->sequence, 3, memory_order_relaxed);
        atomic_thread_fence(memory_order_release);
        atomic_store_explicit(&heartbeat->last_site_id, FIRST_SITE, memory_order_relaxed);
        atomic_store_explicit(&heartbeat->running_since_mono_ns, keel_monotonic_now_ns(), memory_order_relaxed);
        atomic_store_explicit(&heartbeat->active_state, 1, memory_order_relaxed);
        atomic_store_explicit(&state->sequence, 4, memory_order_release);
        puts("READY");
        assert(fflush(stdout) == 0);
        for (;;) atomic_signal_fence(memory_order_seq_cst);
    }
#else
    portable_open(path);
#endif

    if (strcmp(mode, "abort") == 0) abort();
    assert(strcmp(mode, "overflow") == 0);
    volatile int64_t limit = INT64_MAX;
    int64_t sum;
    if (__builtin_add_overflow(limit, 1, &sum)) {
#if defined(__linux__)
        keel_trap_with_kind(KEEL_TRAP_KIND_ARITHMETIC_OVERFLOW, "P0 checked addition overflow");
#else
        portable_write_fatal(KEEL_OBS_TRAP_ARITH_OVERFLOW);
        _Exit(101);
#endif
    }
    return 1;
}
