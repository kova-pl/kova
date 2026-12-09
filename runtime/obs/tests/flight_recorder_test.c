// Linux: cc -std=c11 -pthread -Iruntime/abi/include -Iruntime/native runtime/obs/tests/flight_recorder_test.c
#define _GNU_SOURCE
#include "../flight_recorder.inc"

#include <assert.h>

static void test_publication(const char* dir, const char* path) {
    keel_obs_shm_oob_handle_t handle;
    assert(keel_obs_shm_oob_open(&handle, dir, path, 0, 42, 0) == 0);
    assert(handle.is_shared_file);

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

int main(void) {
    char dir[] = "/tmp/keel-flight-test.XXXXXX";
    assert(mkdtemp(dir));
    char path[sizeof(dir) + 16];
    assert(snprintf(path, sizeof(path), "%s/flight.shm", dir) > 0);
    test_publication(dir, path);
    assert(unlink(path) == 0);
    assert(rmdir(dir) == 0);
}
