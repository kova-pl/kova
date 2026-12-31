// Linux CTest links the recorder and watchdog policy objects built by Kova.
#define _GNU_SOURCE
// Test assertions also execute setup calls in Release CTest builds.
#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdlib.h>

#include "kova/runtime/rt_core.h"

void keel_trap_with_kind(keel_trap_kind_t kind, const char* msg) {
    (void)kind;
    (void)msg;
    abort();
}

void kova_heartbeat_set_flight_active(bool active) {
    (void)active;
}

static unsigned recorder_lock_attempts;
static atomic_bool fatal_guard_contended;

static bool observe_fatal_guard(volatile atomic_flag* flag, memory_order order) {
    bool busy = atomic_flag_test_and_set_explicit(flag, order);
    if (busy) atomic_store_explicit(&fatal_guard_contended, true, memory_order_release);
    return busy;
}

static int count_recorder_trylock(pthread_mutex_t* mutex) {
    ++recorder_lock_attempts;
    return pthread_mutex_trylock(mutex);
}

#define pthread_mutex_trylock count_recorder_trylock
#undef atomic_flag_test_and_set_explicit
#define atomic_flag_test_and_set_explicit observe_fatal_guard
static atomic_bool stop_copy, copying;
static void pause_copy(void) {
    if (!stop_copy) return;
    copying = true;
    while (stop_copy) sched_yield();
}
#define KEEL_FLIGHT_TEST_EDGE_COPY pause_copy
#include "../../native/flight_recorder.inc"
#undef pthread_mutex_trylock
#undef atomic_flag_test_and_set_explicit

static void test_wait_recorder_lock(void) {
    keel_obs_shm_oob_handle_t handle;
    keel_wait_identity_t id = {7, 8, 9};
    flight_publish_wait(KEEL_WAIT_OBS_PARK, id);
    flight_publish_wait(KEEL_WAIT_OBS_IO_SUBMIT, id);
    assert(recorder_lock_attempts == 0);

    assert(keel_obs_shm_oob_open(&handle, NULL, NULL, 0, 41, 0) == 0);
    flight_publish_wait(KEEL_WAIT_OBS_PARK, id);
    flight_publish_wait(KEEL_WAIT_OBS_IO_SUBMIT, id);
    assert(recorder_lock_attempts == 2);
    keel_obs_shm_event64_t event;
    assert(keel_flight_read_event(handle.hdr, 1, &event) && event.kind == KEEL_WAIT_OBS_PARK);
    assert(keel_flight_read_event(handle.hdr, 2, &event) && event.kind == KEEL_WAIT_OBS_IO_SUBMIT);
    assert(event.arg0 == 7 && event.arg1 == 8 && event.arg2 == 9);

    keel_obs_shm_oob_close(&handle);
    flight_publish_wait(KEEL_WAIT_OBS_PARK, id);
    flight_publish_wait(KEEL_WAIT_OBS_IO_SUBMIT, id);
    assert(recorder_lock_attempts == 2);
}

static void test_publication(const char* dir, const char* path) {
    keel_obs_shm_oob_handle_t handle;
    assert(keel_obs_shm_oob_open(&handle, dir, path, 0, 42, 0) == 0);
    assert(handle.is_shared_file);
    assert(handle.hdr->version == KEEL_OBS_SHM_VERSION_V2);

    keel_obs_shm_event64_t event = {.site_id = 11};
    keel_obs_shm_oob_publish_event(&handle, &event);
    atomic_store(&handle.hdr->write_cursor, UINT64_MAX);
    event.site_id = 12;
    keel_obs_shm_oob_publish_event(&handle, &event);
    assert(atomic_load(&handle.hdr->write_cursor) == 2);
    assert(keel_flight_read_event(handle.hdr, 1, &event) && event.site_id == 11);
    assert(keel_flight_read_event(handle.hdr, 2, &event) && event.site_id == 12);

    assert(pthread_mutex_lock(&flight_lock) == 0);
    keel_obs_shm_oob_record_fatal_trap(&handle, 1, 13, 14, 15, 16, 17);
    keel_obs_shm_fatal_v1_t fatal;
    assert(keel_obs_shm_oob_read_ro(path, &fatal, NULL, NULL) == 0);
    assert(fatal.valid && fatal.restart_gen == 42 && fatal.site_id == 13 && fatal.rhs_val == 17);
    keel_obs_record_global_invariant_fatal(21, 22, 23, 24, 25, 26);
    assert(keel_obs_shm_oob_read_ro(path, &fatal, NULL, NULL) == 0);
    assert(fatal.valid && fatal.site_id == 21 && fatal.transcript_hash == 24);
    assert(pthread_mutex_unlock(&flight_lock) == 0);
    keel_obs_shm_oob_close(&handle);
}

static void test_watchdog_classification(void) {
    keel_flight_pressure_t pressure = {.available = 1, .nivcsw_delta = 10};
    keel_heartbeat_snapshot_t hb = {.since = 1000000, .active = 1};
    assert(keel_obs_flight_classify(hb.since, hb.active, 6000000, 1000000, (uintptr_t)&pressure) == 2);
    atomic_store(&pressure.cpu_some_bps, 5);
    atomic_store(&pressure.cpu_full_bps, 1);
    assert(keel_obs_flight_classify(hb.since, hb.active, 6000000, 1000000, (uintptr_t)&pressure) == 2);
    atomic_store(&pressure.cpu_some_bps, 2499);
    assert(keel_obs_flight_classify(hb.since, hb.active, 6000000, 1000000, (uintptr_t)&pressure) == 2);
    atomic_store(&pressure.cpu_some_bps, 2500);
    assert(keel_obs_flight_classify(hb.since, hb.active, 6000000, 1000000, (uintptr_t)&pressure) == 3);
    atomic_store(&pressure.cpu_some_bps, 0);
    atomic_store(&pressure.cpu_full_bps, 2500);
    assert(keel_obs_flight_classify(hb.since, hb.active, 6000000, 1000000, (uintptr_t)&pressure) == 3);
}

static void test_boot_contract_policy(void) {
    keel_boot_contract_header_v1_t boot;
    keel_obs_populate_boot_contract_v1(&boot, 0, KEEL_OBS_RECOVERY_RUNNING_SNAPSHOT,
                                       0, 0, 1024, 1, 0, 0, 0, 512);
    const uint32_t flags = KEEL_BOOT_FLAG_DEGRADED_OPT_O0 | KEEL_BOOT_FLAG_MEM_QUOTA_INVERSION |
                           KEEL_BOOT_FLAG_FALLBACK_MAP_PRIVATE;
    assert(boot.boot_flags == flags);
    assert(keel_obs_flight_boot_flags(2, true, -1, 0, 150, 100, 5, 64, 65) ==
           (KEEL_BOOT_FLAG_CPU_QUOTA_SUBCORE | KEEL_BOOT_FLAG_FD_RLIMIT_INVERSION));
    assert(keel_obs_flight_boot_flags(2, true, -1, 0, INT64_MAX, INT64_MAX, 2, 0, 0) == 0);
}

static void* close_secondary(void* handle) {
    keel_obs_shm_oob_close(handle);
    return NULL;
}

static void record_abort(int sig) {
    (void)sig;
    flight_record_process_fatal(KEEL_OBS_TRAP_SIGABRT, 0);
}

static void test_fatal_during_secondary_close(keel_obs_shm_header_t* mapping) {
    keel_obs_shm_oob_handle_t secondary;
    assert(keel_obs_shm_oob_open(&secondary, NULL, NULL, 0, 44, 0) == 0);
    struct sigaction action = {.sa_handler = record_abort}, previous;
    sigemptyset(&action.sa_mask);
    assert(sigaction(SIGABRT, &action, &previous) == 0);
    // Keep close in its critical section until SIGABRT has been delivered.
    assert(flight_try_fatal());
    pthread_t closer;
    assert(pthread_create(&closer, NULL, close_secondary, &secondary) == 0);
    int lock_status = 0;
    for (unsigned i = 0; i < 1000; ++i) {
        lock_status = pthread_mutex_trylock(&flight_lock);
        if (lock_status != 0) break;
        assert(pthread_mutex_unlock(&flight_lock) == 0);
        usleep(1000);
    }
    assert(lock_status == EBUSY);
    assert(raise(SIGABRT) == 0);
    keel_obs_shm_fatal_v1_t fatal;
    assert(keel_flight_read_fatal(mapping, &fatal));
    assert(fatal.valid && fatal.trap_kind == KEEL_OBS_TRAP_SIGABRT && fatal.restart_gen == 43);
    flight_release_fatal();
    assert(pthread_join(closer, NULL) == 0);
    assert(sigaction(SIGABRT, &previous, NULL) == 0);
}

typedef struct {
    const void* lock;
    keel_flight_mutex_action_t action;
} edge_removal_t;

static void* remove_mutex_edges(void* arg) {
    edge_removal_t* removal = arg;
    keel_obs_flight_comutex(removal->lock, 2, removal->action);
    return NULL;
}

static void test_edge_removal_during_fatal(keel_obs_shm_header_t* mapping) {
    // Exercise two owners in the same hash bucket.
    _Alignas(16) const unsigned char locks[2] = {0};
    atomic_flag* guards[] = {&flight_fatal_busy, &flight_process_fatal_busy};
    const keel_flight_mutex_action_t actions[] = {KEEL_FLIGHT_MUTEX_RETIRE, KEEL_FLIGHT_MUTEX_RELEASE};
    for (unsigned guard = 0; guard < 2; ++guard) {
        for (unsigned action = 0; action < 2; ++action) {
            keel_obs_flight_comutex(&locks[0], 1, KEEL_FLIGHT_MUTEX_ACQUIRE);
            keel_obs_flight_comutex(&locks[0], 2, KEEL_FLIGHT_MUTEX_WAIT);
            keel_obs_flight_comutex(&locks[0], 3, KEEL_FLIGHT_MUTEX_WAIT);
            keel_obs_flight_comutex(&locks[1], 4, KEEL_FLIGHT_MUTEX_ACQUIRE);
            keel_obs_flight_comutex(&locks[1], 5, KEEL_FLIGHT_MUTEX_WAIT);
            flight_collect_edges();
            assert(mapping->lock_edge_count == 0);
            keel_obs_flight_comutex(&locks[0], 2, KEEL_FLIGHT_MUTEX_PARK);
            keel_obs_flight_comutex(&locks[0], 3, KEEL_FLIGHT_MUTEX_PARK);
            keel_obs_flight_comutex(&locks[1], 5, KEEL_FLIGHT_MUTEX_PARK);
            flight_collect_edges();
            assert(mapping->lock_edge_count == 3);

            assert(!observe_fatal_guard(guards[guard], memory_order_acquire));
            atomic_store_explicit(&fatal_guard_contended, false, memory_order_relaxed);
            edge_removal_t removal = {.lock = &locks[0], .action = actions[action]};
            pthread_t remover;
            assert(pthread_create(&remover, NULL, remove_mutex_edges, &removal) == 0);
            assert(pthread_join(remover, NULL) == 0);
            assert(!atomic_load(&fatal_guard_contended));
            flight_publish_fatal(mapping, (keel_obs_shm_fatal_v1_t){.site_id = 97});
            atomic_flag_clear_explicit(guards[guard], memory_order_release);
            flight_collect_edges();

            assert(mapping->lock_edge_count == (action == 0 ? 2u : 1u));
            bool other_waiter = false;
            for (unsigned i = 0; i < mapping->lock_edge_count; ++i) {
                uint64_t waiter = mapping->lock_edges[i].waiter_task_id_gen;
                assert(waiter == 5 || (action == 0 && waiter == 3));
                if (waiter == 5) other_waiter = true;
            }
            assert(other_waiter);
            keel_obs_shm_fatal_v1_t fatal;
            assert(keel_flight_read_fatal(mapping, &fatal) && fatal.valid && fatal.site_id == 97);
            assert(!(atomic_load_explicit(&mapping->seqlock, memory_order_acquire) & 1u));
            keel_obs_flight_comutex(&locks[0], 1, KEEL_FLIGHT_MUTEX_RELEASE);
            keel_obs_flight_comutex(&locks[1], 4, KEEL_FLIGHT_MUTEX_RELEASE);
            flight_collect_edges();
            assert(mapping->lock_edge_count == 0);
        }
    }
}

static void test_bounded_owners(keel_obs_shm_header_t* mapping) {
    _Alignas(8) unsigned char locks[8] = {0};
    flight_registry_t* r = atomic_load(&process_flight_writer)->registry;
    assert(r && r->version == 2);
    uint64_t before = r->lock_tracking_overflow;
    for (unsigned i = 0; i < 5; ++i)
        keel_obs_flight_comutex(locks+i, 10+i, KEEL_FLIGHT_MUTEX_ACQUIRE);
    assert(r->lock_tracking_overflow == before + 1);
    obs_lock_cell_t* first = NULL;
    unsigned held = 0;
    for (size_t i = 0; i < sizeof(r->cells) / sizeof(r->cells[0]); ++i) {
        obs_lock_cell_t* c = r->cells+i;
        if (c->state != OBS_LOCK_HELD) continue;
        assert(c->owner_task >= 10 && c->owner_task < 14);
        if (c->owner_task == 10) first = c;
        ++held;
    }
    assert(first && held == 4);
    obs_lock_lifecycle_t observed;
    ++first->version;
    assert(!flight_held(first, (uintptr_t)locks, &observed));
    ++first->version;
    flight_collect_edges();
    first->hold_site = 789;
    assert(flight_held(first, (uintptr_t)locks, &observed));
    assert(observed.site_id == 789 && observed.observed_owner == 10);
    flight_track(r, (uintptr_t)locks, 50, KEEL_FLIGHT_MUTEX_WAIT, 123, 0, 10);
    keel_obs_flight_comutex(locks, 50, KEEL_FLIGHT_MUTEX_PARK);
    flight_collect_edges();
    assert(mapping->lock_edge_count == 1 && mapping->lock_edges[0].hold_site_id == 789 &&
           mapping->lock_edges[0].wait_site_id == 123);
    keel_obs_flight_comutex(locks, 50, KEEL_FLIGHT_MUTEX_RETIRE);
    uint64_t previous = first->resource_gen;
    for (unsigned i = 0; i < 4; ++i)
        keel_obs_flight_comutex(locks+i, 10+i, KEEL_FLIGHT_MUTEX_RELEASE);
    flight_collect_edges();

    // Keep the waiter parked across address reuse. Even the same owner and
    // hold number must not make an old wait refer to the new lock.
    keel_obs_flight_comutex(locks, 0, KEEL_FLIGHT_MUTEX_INIT);
    keel_obs_flight_comutex(locks, 10, KEEL_FLIGHT_MUTEX_ACQUIRE);
    keel_obs_flight_comutex(locks, 11, KEEL_FLIGHT_MUTEX_WAIT);
    keel_obs_flight_comutex(locks, 11, KEEL_FLIGHT_MUTEX_PARK);
    flight_collect_edges();
    assert(mapping->lock_edge_count == 1 && first->hold_gen == 1);
    assert(first->resource_gen != previous);
    previous = first->resource_gen;
    keel_obs_flight_comutex(locks, 10, KEEL_FLIGHT_MUTEX_RELEASE);
    keel_obs_flight_comutex(locks, 0, KEEL_FLIGHT_MUTEX_INIT);
    keel_obs_flight_comutex(locks, 10, KEEL_FLIGHT_MUTEX_ACQUIRE);
    flight_collect_edges();
    assert(first->resource_gen != previous && first->hold_gen == 1);
    assert(r->waits[11] && !mapping->lock_edge_count);
    previous = first->resource_gen;
    keel_obs_flight_comutex(locks, 11, KEEL_FLIGHT_MUTEX_RETIRE);
    keel_obs_flight_comutex(locks, 10, KEEL_FLIGHT_MUTEX_RELEASE);

    // Neither a stopped collector nor a publisher interrupted on its fatal
    // guard can participate in an application lock's progress.
    assert(!observe_fatal_guard(&flight_fatal_busy, memory_order_acquire));
    for (unsigned i = 0; i < 1000000; ++i) {
        keel_obs_flight_comutex(locks, 0, KEEL_FLIGHT_MUTEX_INIT);
        keel_obs_flight_comutex(locks, 10, KEEL_FLIGHT_MUTEX_ACQUIRE);
        assert(flight_held(first, (uintptr_t)locks, &observed));
        assert(observed.resource_gen != previous && observed.hold_gen == 1);
        previous = observed.resource_gen;
        if (!(i % 256)) {
            keel_obs_flight_comutex(locks, 11, KEEL_FLIGHT_MUTEX_WAIT);
            keel_obs_flight_comutex(locks, 11, KEEL_FLIGHT_MUTEX_PARK);
            keel_obs_flight_comutex(locks, 11, KEEL_FLIGHT_MUTEX_RETIRE);
            assert(!r->waits[11]);
        }
        keel_obs_flight_comutex(locks, 10, KEEL_FLIGHT_MUTEX_RELEASE);
        assert(first->state == OBS_LOCK_FREE);
    }
    atomic_flag_clear_explicit(&flight_fatal_busy, memory_order_release);
    assert(r->lock_tracking_overflow > before + 1);
    flight_collect_edges();
    assert(!mapping->lock_edge_count);
}

static void* project(void* unused) {
    (void)unused;
    flight_collect_edges();
    return NULL;
}

static void test_fatal_during_projection(keel_obs_shm_header_t* mapping) {
    mapping->fatal_packet.valid = 0;
    stop_copy = true;
    pthread_t watcher;
    assert(!pthread_create(&watcher, NULL, project, NULL));
    while (!copying) sched_yield();
    assert(mapping->edge_sequence & 1);
    flight_record_process_fatal(KEEL_OBS_TRAP_SIGABRT, 777);
    keel_obs_shm_fatal_v1_t fatal;
    assert(keel_flight_read_fatal(mapping, &fatal) && fatal.valid && fatal.task_id_gen == 777);
    stop_copy = false;
    assert(!pthread_join(watcher, NULL));
    assert(!(mapping->edge_sequence & 1));
}

static void* short_producer(void* lock) {
    keel_obs_flight_comutex(lock, 71, KEEL_FLIGHT_MUTEX_WAIT);
    keel_obs_flight_comutex(lock, 71, KEEL_FLIGHT_MUTEX_PARK);
    return NULL;
}

static void test_producer_reuse(keel_obs_shm_header_t* mapping) {
    flight_registry_t* r = atomic_load(&process_flight_writer)->registry;
    uint64_t before = r->lock_tracking_overflow;
    int lock = 0;
    keel_obs_flight_comutex(&lock, 70, KEEL_FLIGHT_MUTEX_ACQUIRE);
    for (unsigned i = 0; i < r->capacity + 32; ++i) {
        pthread_t t;
        assert(!pthread_create(&t, NULL, short_producer, &lock));
        assert(!pthread_join(t, NULL));
    }
    assert(r->lock_tracking_overflow == before);
    flight_collect_edges();
    assert(mapping->lock_edge_count == 1 && mapping->lock_edges[0].waiter_task_id_gen == 71);
    // Overflow the main producer. The exited producer's live edge survives.
    for (unsigned i = 0; i < 300; ++i)
        keel_obs_flight_comutex(&lock, 72, KEEL_FLIGHT_MUTEX_WAIT);
    assert(r->lock_tracking_overflow > before);
    flight_collect_edges();
    assert(mapping->lock_edge_count == 1 && mapping->lock_edges[0].waiter_task_id_gen == 71);
    keel_obs_flight_comutex(&lock, 70, KEEL_FLIGHT_MUTEX_RELEASE);
    flight_collect_edges();
    assert(!mapping->lock_edge_count);
}

static void test_process_recorder(const char* dir, const char* path) {
    assert(unsetenv("KEEL_OBS_FLIGHT_RECORDER") == 0);
    keel_obs_flight_start();
    assert(keel_obs_shm_oob_open(&process_flight, dir, path, 0, 43, 0) == 0);
    keel_obs_shm_header_t* mapping = process_flight.hdr;
    const int fd = process_flight.fd;
    assert(fd >= 0);
    test_fatal_during_secondary_close(mapping);
    test_edge_removal_during_fatal(mapping);
    test_producer_reuse(mapping);
    test_bounded_owners(mapping);
    test_fatal_during_projection(mapping);
    flight_start_watchdog(mapping);
    const int wake = flight_watchdog_wake;
    assert(wake >= 0);
    keel_flight_watchdog_t* watchdog = (void*)keel_flight_watchdog(mapping);
    for (unsigned i = 0; i < 1000 && atomic_load(&watchdog->pressure.sequence) == 0; ++i)
        usleep(1000);
    assert(atomic_load(&watchdog->pressure.sequence) != 0);

    keel_flight_carrier_state_t* state;
    assert(keel_obs_flight_attach(&state));
    process_flight_pid = getpid();
    flight_close_process();
    assert(flight_watchdog_wake == -1 && fcntl(wake, F_GETFD) == -1 && errno == EBADF);
    assert(fcntl(fd, F_GETFD) == -1 && errno == EBADF);
    assert(!keel_obs_flight_attach(&state));
    unsigned char resident;
    assert(mincore(mapping, 4096, &resident) == 0);
    keel_obs_flight_detach(state);
    assert(mincore(mapping, 4096, &resident) == 0);
    flight_close_process();
}

int main(void) {
    test_wait_recorder_lock();
    test_watchdog_classification();
    test_boot_contract_policy();
    char dir[] = "/tmp/keel-flight-test.XXXXXX";
    assert(mkdtemp(dir));
    char path[sizeof(dir) + 16];
    assert(snprintf(path, sizeof(path), "%s/flight.shm", dir) > 0);
    test_publication(dir, path);
    assert(unlink(path) == 0);
    test_process_recorder(dir, path);
    assert(unlink(path) == 0);
    assert(rmdir(dir) == 0);
}
