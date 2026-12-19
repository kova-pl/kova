#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#endif
#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include <kova/runtime/kova_obs_ring.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>

static kova_obs_slot_v1_t kova_obs_slots[4096];

static void kova_obs_check_file(const char *path) {
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 4096};
    assert(kova_obs_ring_decode_file(path, &snap));
    assert(snap.header.worker_id == 789 && snap.header.process_incarnation == 42);
    assert(snap.header.build_id[0] == 77 && snap.header.frozen_epoch);
    assert(snap.header.trigger_task_id == 93 && snap.header.trigger_kind == 12);
    assert(snap.header.publish_seq == 4100 && snap.header.dropped == 5);
    assert(snap.count == 4095);
    for (size_t i = 0; i < snap.count; ++i)
        assert(snap.slots[i].task_id == i + 5);
    keel_obs_event_rec_t rec;
    uint32_t mask;
    kova_obs_slot_expand_v1(snap.slots, &snap.header, &rec, &mask);
    assert(mask == (KOVA_OBS_UNAVAILABLE_REQUEST_TAG | KOVA_OBS_UNAVAILABLE_GENERATION |
                    KOVA_OBS_UNAVAILABLE_FIELD2));
    assert(!rec.request_tag && !rec.generation && !rec.fields[2]);
    assert(rec.mono_ns == snap.slots[0].mono_ns && rec.entity_id == 5 && rec.worker_id == 789);
    assert(rec.site_id == 29 && rec.event_kind == KOVA_OBS_KIND_UNPARK && rec.flags == KOVA_OBS_AUX_OVERFLOW);
    assert((uint64_t)rec.fields[0] == UINT64_MAX && rec.fields[1] == UINT32_MAX);
}

#ifndef _WIN32
static void kova_obs_check_abrupt_exit(void) {
    int channel[2];
    assert(pipe(channel) == 0);
    pid_t pid = fork();
    assert(pid >= 0);
    if (!pid) {
        close(channel[0]);
        assert(kova_obs_ring_acquire_worker(7));
        const char *path = kova_obs_ring_worker_path(7);
        size_t len = strlen(path) + 1;
        assert(write(channel[1], path, len) == (ssize_t)len);
        for (unsigned i = 0; i < 4096; ++i)
            kova_obs_emit_slot(KOVA_OBS_SITE_TASK_PARK, KOVA_OBS_KIND_PARK, 0, i, 0, 0);
        assert(kova_obs_ring_freeze(1, 7, NULL));
        _exit(0); // No shutdown, unmap or stdio cleanup.
    }
    close(channel[1]);
    char path[4096];
    ssize_t len = read(channel[0], path, sizeof(path));
    close(channel[0]);
    int status;
    assert(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && !WEXITSTATUS(status));
    assert(len > 0 && !path[len - 1]);
    // Simulate an in-flight writer touching the spare slot after the cut.
    FILE *file = fopen(path, "r+b");
    assert(file && !fseek(file, sizeof(kova_obs_worker_ring_hdr_t), SEEK_SET));
    kova_obs_slot_v1_t torn = {.task_id = UINT64_MAX};
    assert(fwrite(&torn, sizeof(torn) / 2, 1, file) == 1);
    assert(!fclose(file));
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 4096};
    assert(kova_obs_ring_decode_file(path, &snap));
    assert(snap.count == 4095 && snap.slots[0].task_id == 1 && snap.slots[4094].task_id == 4095);
    assert(!remove(path));
}
#endif

int main(void) {
    const unsigned sites[] = {KOVA_OBS_SITE_TASK_UNPARK,           KOVA_OBS_SITE_TASK_DRAIN_WAIT,
                              KOVA_OBS_SITE_ARENA_CHUNK_BORROW,    KOVA_OBS_SITE_CHUNK_POOL_MISS,
                              KOVA_OBS_SITE_ARENA_ADAPTIVE_SHRINK, KOVA_OBS_SITE_ARENA_RELEASE_OS,
                              KOVA_OBS_SITE_LEDGER_QUOTA_CROSS,    KOVA_OBS_SITE_ARENA_BLOAT_RETIRE};
    assert(KOVA_OBS_SITE_IO_ORPHAN_CQE == 28);
    for (unsigned i = 0; i < 8; ++i)
        assert(sites[i] == 29 + i);
    // Exact field offsets are checked by the public header in every build.
    assert(sizeof(kova_obs_slot_v1_t) == 32 && _Alignof(kova_obs_slot_v1_t) == 8);
#ifdef _WIN32
    _putenv_s("KOVA_OBS_RING_SLOTS", "");
#else
    unsetenv("KOVA_OBS_RING_SLOTS");
    kova_obs_check_abrupt_exit();
#endif
    uint8_t build[32] = {77};
    assert(kova_obs_ring_init(42, build));
    assert(kova_obs_ring_mapped_bytes() == 0);
    const kova_obs_worker_ring_hdr_t *h = kova_obs_ring_acquire_worker(789);
    assert(h && h->slot_capacity == 4096 && !((uintptr_t)h % 64));
    for (unsigned i = 0; i < 4100; ++i)
        kova_obs_emit_slot(KOVA_OBS_SITE_TASK_UNPARK, KOVA_OBS_KIND_UNPARK, KOVA_OBS_AUX_OVERFLOW, i,
                           UINT64_MAX, UINT32_MAX);
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 2};
    assert(kova_obs_ring_read_worker_snapshot(789, &snap));
    assert(snap.count == 2 && snap.slots[0].task_id == 4098 && h->dropped == 5);
    char path[4096];
    strcpy(path, kova_obs_ring_worker_path(789));
    assert(!kova_obs_ring_decode_file(path, &snap));
    kova_obs_freeze_summary_t summary;
    assert(kova_obs_ring_freeze(12, 93, &summary));
    assert(summary.workers == 1 && summary.retained == 4095 && summary.dropped == 5);
    kova_obs_emit_slot(1, 1, 0, 0, 0, 0);
    assert(h->publish_seq == 4100 && !kova_obs_ring_acquire_worker(99));
    kova_obs_ring_shutdown();
#ifndef _WIN32
    struct stat st;
    assert(!stat(path, &st) && (st.st_mode & 0777) == 0600);
    pid_t pid = fork();
    assert(pid >= 0);
    if (!pid) {
        kova_obs_check_file(path);
        _exit(0);
    }
    int status;
    assert(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && !WEXITSTATUS(status));
#else
    kova_obs_check_file(path);
#endif
    assert(!remove(path));
    for (unsigned count = 4096; count <= 16384; count *= 4) {
        if (count == 16384) {
#ifdef _WIN32
            _putenv_s("KOVA_OBS_RING_SLOTS", "16384");
#else
            setenv("KOVA_OBS_RING_SLOTS", "16384", 1);
#endif
        }
        size_t bytes = sizeof(*h) + count * 32;
        unsigned limit = KOVA_OBS_RING_MAX_TOTAL_BYTES / bytes;
        for (unsigned i = 0; i < limit; ++i)
            assert(kova_obs_ring_acquire_worker(i));
        assert(!kova_obs_ring_acquire_worker(limit));
        assert(kova_obs_ring_mapped_bytes() == limit * bytes);
        kova_obs_ring_test_reset();
        assert(!kova_obs_ring_mapped_bytes());
    }
    return 0;
}
