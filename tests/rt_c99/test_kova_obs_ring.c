#ifdef _WIN32
#include <windows.h>
#else
#define _POSIX_C_SOURCE 200809L
#include <sys/stat.h>
#include <sys/wait.h>
#include <pthread.h>
#include <unistd.h>
#endif
#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include <stdatomic.h>
#include <kova/runtime/kova_obs.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>

#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif
#ifdef __linux__
#include <dirent.h>
#include <signal.h>
#include <sys/resource.h>
#endif

static void kova_obs_check_image(const kova_obs_ring_header_t *h) {
    uintptr_t pc = (uintptr_t)&kova_obs_check_image;
    assert(!kova_obs_pc_to_loc_rva(0) && !kova_obs_pc_to_loc_rva((uintptr_t)h));
#if defined(__APPLE__) || defined(__linux__) || defined(_WIN32)
    assert(kova_obs_caller_rva() & KOVA_OBS_LOC_RVA_TAG);
    assert(kova_obs_pc_to_loc_rva(pc) & KOVA_OBS_LOC_RVA_TAG);
#endif
#ifdef __APPLE__
    const struct mach_header_64 *mh = (const void *)_dyld_get_image_header(0);
    assert(h->build_id_kind == KOVA_OBS_BUILD_ID_MACHO && h->build_id_len == 16);
    assert(memcmp(h->build_id, (uint8_t[16]){0}, 16));
    assert(kova_obs_pc_to_loc_rva(pc) == (KOVA_OBS_LOC_RVA_TAG | (uint32_t)(pc - (uintptr_t)mh)));
    const struct load_command *cmd = (const void *)(mh + 1);
    for (uint32_t i = 0; i < mh->ncmds; ++i) {
        if (cmd->cmd == LC_UUID) {
            const struct uuid_command *uuid = (const void *)cmd;
            assert(!memcmp(uuid->uuid, h->build_id, 16));
            return;
        }
        cmd = (const void *)((const uint8_t *)cmd + cmd->cmdsize);
    }
    assert(0 && "missing LC_UUID");
#elif defined(__linux__)
    assert(!h->build_id_len || (h->build_id_kind == KOVA_OBS_BUILD_ID_ELF && h->build_id_len <= 32));
#elif defined(_WIN32)
    assert(!h->build_id_len || (h->build_id_kind == KOVA_OBS_BUILD_ID_PE_RSDS && h->build_id_len == 20));
#endif
}

static kova_obs_record_t kova_obs_slots[4096];

static void kova_obs_check_file(const char *path) {
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 4096};
    assert(kova_obs_ring_decode_file(path, &snap));
    assert(snap.header.worker_id == 789 && snap.header.run_id[0] == 42);
    assert(snap.header.flags & KOVA_OBS_FLAG_FROZEN);
    assert(snap.header.next_seq == 4101 && snap.header.dropped_events == 10);
    assert(snap.count == 4091);
    for (size_t i = 0; i + 1 < snap.count; ++i) {
        const kova_obs_record_t *r = &snap.slots[i];
        assert(r->task_id == i + 10 && r->event_kind == KOVA_OBS_EV_TASK_UNPARK);
        assert(r->flags == 0x1234 && r->loc_id == 33 && r->arg0 == UINT64_MAX && r->arg1 == UINT64_MAX);
    }
    assert(snap.slots[4090].event_kind == KOVA_OBS_EV_RING_FREEZE);
    assert(snap.slots[4090].task_id == 93 && snap.slots[4090].arg0 == 12);
}

static void kova_obs_check_epoch(void) {
    const kova_obs_ring_header_t *h = kova_obs_ring_acquire_worker(1);
    assert(h);
#ifdef _WIN32
    Sleep(4100);
#else
    sleep(5);
#endif
    kova_obs_emit(KOVA_OBS_EV_POLL_BEGIN, 0, 1, 0, 0, 0);
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 2};
    assert(kova_obs_ring_read_worker_snapshot(1, &snap) && snap.count == 2);
    assert(snap.slots[0].event_kind == KOVA_OBS_EV_TIME_EPOCH);
    assert(snap.slots[0].arg0 >= h->origin_ticks + 0xf0000000u);
    assert(snap.slots[1].event_kind == KOVA_OBS_EV_POLL_BEGIN && !snap.slots[1].delta_ticks);
#ifndef _WIN32
    // Force the epoch marker out of the ring and exceed the merged file limit.
    for (unsigned id = 1; id <= 5; ++id) {
        assert(kova_obs_ring_acquire_worker(id));
        for (unsigned i = 0; i < 4100; ++i)
            kova_obs_emit(KOVA_OBS_EV_COMPILE_SLOW_UNIT, 0, id, 0, i, 1);
    }
    char path[] = "/tmp/kova_obs_wrap_XXXXXX";
    int fd = mkstemp(path);
    assert(fd >= 0 && !close(fd) && kova_obs_ring_dump_to_file(path));
    assert(kova_obs_ring_decode_file(path, &snap) && snap.count == 2);
    assert(snap.header.slot_count == KOVA_OBS_RING_MAX_SLOTS);
    assert(snap.header.dropped_events >= 5 * 4100 - KOVA_OBS_RING_MAX_SLOTS);
    assert(snap.slots[1].task_id == 5 && snap.slots[1].arg0 == 4099);
    FILE *file = fopen(path, "rb");
    assert(file && !fseek(file, sizeof(*h) + sizeof(kova_obs_record_t), SEEK_SET));
    assert(fread(snap.slots, sizeof(*snap.slots), 1, file) == 1 && !fclose(file));
    assert(snap.slots[0].event_kind == KOVA_OBS_EV_TIME_EPOCH && snap.slots[0].arg0 > h->origin_ticks);
    assert(!remove(path));
#endif
    kova_obs_ring_test_reset();
}

#ifndef _WIN32
static void kova_obs_check_dump(const char *exe) {
    char path[] = "/tmp/kova_obs_dump_XXXXXX";
    int fd = mkstemp(path);
    assert(fd >= 0 && !close(fd));
    unsetenv("KOVA_OBS_DUMP_ON_EXIT");
    kova_obs_emit(KOVA_OBS_EV_UI_FRAME_BEGIN, 0, 0, 0, 1, 2);
    assert(!kova_obs_ring_mapped_bytes() && !kova_obs_ring_dump_to_file(path));
    pid_t pid = fork();
    assert(pid >= 0);
    if (!pid) {
        assert(!setenv("KOVA_OBS_DUMP_ON_EXIT", path, 1));
        execlp(exe, exe, "--emit", (char *)NULL);
        _exit(1);
    }
    int status;
    assert(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && !WEXITSTATUS(status));
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 4096};
    assert(kova_obs_ring_decode_file(path, &snap));
    assert(snap.count == 2 && snap.header.next_seq == 2 && snap.header.slot_count == 2);
    assert(snap.slots[0].event_kind == KOVA_OBS_EV_TIME_EPOCH);
    assert(snap.slots[1].event_kind == 0x6003 && snap.slots[1].arg0 == 123 && snap.slots[1].arg1 == UINT64_MAX);

    const uint16_t kinds[] = {
        KOVA_OBS_EV_COMPILE_PHASE_BEGIN, KOVA_OBS_EV_UI_FRAME_BEGIN,
        KOVA_OBS_EV_COMPILE_PHASE_END, KOVA_OBS_EV_UI_FRAME_END,
        KOVA_OBS_EV_COMPILE_SLOW_UNIT, KOVA_OBS_EV_UI_REACTIVE_FLUSH,
        KOVA_OBS_EV_UI_SCROLL_FALLBACK, KOVA_OBS_EV_UI_CACHE_PRESSURE, KOVA_OBS_EV_UI_FAST_REFRESH,
    };
    const kova_obs_ring_header_t *h = kova_obs_ring_acquire_worker(0);
    assert(h && !kova_obs_ring_dump_to_file(NULL) && !kova_obs_ring_dump_to_file(""));
    for (unsigned i = 0; i < sizeof(kinds) / sizeof(*kinds); ++i) {
        assert(kova_obs_ring_acquire_worker(i % 2));
        kova_obs_emit(kinds[i], i == 3, i, 42, i + 1, UINT64_MAX - i);
    }
    assert(kova_obs_ring_dump_to_file(path) && !kova_obs_ring_is_frozen());
    assert(kova_obs_ring_decode_file(path, &snap));
    assert(snap.count == 10 && snap.header.slot_count == 10 && snap.header.next_seq == 10);
    assert(snap.header.flags == KOVA_OBS_FLAG_FROZEN && snap.header.origin_ticks == h->origin_ticks);
    assert(!memcmp(snap.header.build_id, h->build_id, sizeof(h->build_id)));
    for (unsigned i = 0; i < 9; ++i) {
        kova_obs_record_t r = snap.slots[i + 1];
        assert(r.delta_ticks >= snap.slots[i].delta_ticks && r.event_kind == kinds[i]);
        assert(r.task_id == i && r.loc_id == 42 && r.flags == (i == 3));
        assert(r.arg0 == i + 1 && r.arg1 == UINT64_MAX - i);
    }
    assert(!remove(path));
    kova_obs_ring_test_reset();
}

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
            kova_obs_emit(KOVA_OBS_EV_TASK_PARK, 0, i, 0, 0, 0);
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
    assert(file && !fseek(file, sizeof(kova_obs_ring_header_t) + 5 * sizeof(kova_obs_record_t), SEEK_SET));
    kova_obs_record_t torn = {.task_id = UINT32_MAX};
    assert(fwrite(&torn, sizeof(torn) / 2, 1, file) == 1);
    assert(!fclose(file));
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 4096};
    assert(kova_obs_ring_decode_file(path, &snap));
    assert(snap.count == 4091 && snap.slots[0].task_id == 6 && snap.slots[4089].task_id == 4095);
    assert(!remove(path));
}
#ifdef __linux__
static size_t kova_obs_count_entries(const char *dir_path) {
    DIR *d = opendir(dir_path);
    assert(d);
    size_t count = 0;
    struct dirent *ent;
    while ((ent = readdir(d)) != NULL) {
        if (strcmp(ent->d_name, ".") && strcmp(ent->d_name, ".."))
            ++count;
    }
    assert(closedir(d) == 0);
    return count;
}

static void kova_obs_check_linux_storage_reservation(void) {
    char dir[] = "/tmp/kova_obs_reserve_XXXXXX";
    assert(mkdtemp(dir));
    const char *prev_env = getenv("KOVA_OBS_RING_DIR");
    char saved_dir[4096];
    bool had_prev = prev_env != NULL;
    if (had_prev) {
        assert(strlen(prev_env) < sizeof(saved_dir));
        strcpy(saved_dir, prev_env);
    }
    assert(setenv("KOVA_OBS_RING_DIR", dir, 1) == 0);

    struct rlimit saved_limit;
    assert(getrlimit(RLIMIT_FSIZE, &saved_limit) == 0);
    void (*saved_sigxfsz)(int) = signal(SIGXFSZ, SIG_IGN);
    assert(saved_sigxfsz != SIG_ERR);

    // Deterministically fail Linux backing storage reservation via RLIMIT_FSIZE.
    struct rlimit small = {.rlim_cur = 4096, .rlim_max = saved_limit.rlim_max};
    assert(setrlimit(RLIMIT_FSIZE, &small) == 0);

    size_t fds_before = kova_obs_count_entries("/proc/self/fd");
    assert(kova_obs_ring_init(77, NULL));
    assert(!kova_obs_ring_acquire_worker(11));
    assert(kova_obs_ring_mapped_bytes() == 0);
    assert(!kova_obs_ring_worker_path(11));
    assert(!kova_obs_ring_is_frozen());
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 16};
    assert(!kova_obs_ring_read_worker_snapshot(11, &snap));
    assert(kova_obs_count_entries(dir) == 0);
    assert(kova_obs_count_entries("/proc/self/fd") == fds_before);

    // Lift the limit and re-bind the same worker ID.
    assert(setrlimit(RLIMIT_FSIZE, &saved_limit) == 0);
    const kova_obs_ring_header_t *h = kova_obs_ring_acquire_worker(11);
    assert(h && h->worker_id == 11 && h->slot_count == KOVA_OBS_RING_DEFAULT_SLOTS);
    assert(kova_obs_ring_mapped_bytes() == 131072);
    const char *wpath = kova_obs_ring_worker_path(11);
    assert(wpath && strncmp(wpath, dir, strlen(dir)) == 0);
    struct stat st;
    assert(stat(wpath, &st) == 0 && st.st_size == 131072);
    assert((uint64_t)st.st_blocks * 512u >= (uint64_t)st.st_size);
    assert(kova_obs_count_entries(dir) == 1);

    // A second worker failing reservation must not disturb existing workers or leak files/FDs.
    assert(setrlimit(RLIMIT_FSIZE, &small) == 0);
    size_t fds_mid = kova_obs_count_entries("/proc/self/fd");
    assert(!kova_obs_ring_acquire_worker(12));
    assert(kova_obs_ring_mapped_bytes() == 131072);
    assert(!kova_obs_ring_worker_path(12));
    assert(kova_obs_ring_worker_path(11) == wpath);
    assert(kova_obs_count_entries(dir) == 1);
    assert(kova_obs_count_entries("/proc/self/fd") == fds_mid);

    assert(setrlimit(RLIMIT_FSIZE, &saved_limit) == 0);
    assert(signal(SIGXFSZ, saved_sigxfsz) != SIG_ERR);

    // Re-bind worker 11 and verify normal emit, dump, freeze, shutdown, and decode.
    assert(kova_obs_ring_acquire_worker(11) == h);
    kova_obs_emit(KOVA_OBS_EV_TASK_UNPARK, 0x22, 101, 7, 1001, 2002);
    kova_obs_emit(KOVA_OBS_EV_POLL_END, 0x33, 102, 8, 3003, 4004);

    char dump_path[4096];
    int dn = snprintf(dump_path, sizeof(dump_path), "%s/merged.kobs", dir);
    assert(dn > 0 && (size_t)dn < sizeof(dump_path));
    assert(kova_obs_ring_dump_to_file(dump_path));
    assert(kova_obs_ring_decode_file(dump_path, &snap));
    assert(snap.count == 3 && snap.slots[0].event_kind == KOVA_OBS_EV_TIME_EPOCH);
    assert(snap.slots[1].event_kind == KOVA_OBS_EV_TASK_UNPARK && snap.slots[1].task_id == 101 &&
           snap.slots[1].arg0 == 1001 && snap.slots[1].arg1 == 2002);
    assert(snap.slots[2].event_kind == KOVA_OBS_EV_POLL_END && snap.slots[2].task_id == 102 &&
           snap.slots[2].arg0 == 3003 && snap.slots[2].arg1 == 4004);
    assert(!remove(dump_path));

    char frozen_path[4096];
    assert(strlen(wpath) < sizeof(frozen_path));
    strcpy(frozen_path, wpath);
    kova_obs_freeze_summary_t summary;
    assert(kova_obs_ring_freeze(5, 102, &summary));
    assert(summary.workers == 1 && summary.retained == 3 && summary.dropped == 0 && !summary.flush_errors);
    kova_obs_ring_shutdown();
    assert(kova_obs_ring_mapped_bytes() == 0);

    assert(kova_obs_ring_decode_file(frozen_path, &snap));
    assert(snap.header.worker_id == 11 && (snap.header.flags & KOVA_OBS_FLAG_FROZEN));
    assert(snap.count == 3);
    assert(snap.slots[0].event_kind == KOVA_OBS_EV_TASK_UNPARK && snap.slots[0].task_id == 101);
    assert(snap.slots[1].event_kind == KOVA_OBS_EV_POLL_END && snap.slots[1].task_id == 102);
    assert(snap.slots[2].event_kind == KOVA_OBS_EV_RING_FREEZE && snap.slots[2].task_id == 102 &&
           snap.slots[2].arg0 == 5);
    assert(!remove(frozen_path));
    assert(rmdir(dir) == 0);

    if (had_prev)
        assert(setenv("KOVA_OBS_RING_DIR", saved_dir, 1) == 0);
    else
        assert(unsetenv("KOVA_OBS_RING_DIR") == 0);
}
#endif
#endif

extern void kova_obs_emit_compile_cache_stat(uint64_t hits, uint64_t misses);


typedef struct {
    uint32_t worker_id;
    atomic_bool *stop;
} kova_obs_close_race_arg_t;

static void kova_obs_close_race_loop(kova_obs_close_race_arg_t *arg) {
    uint64_t seq = 0;
    while (!atomic_load_explicit(arg->stop, memory_order_acquire)) {
        (void)kova_obs_ring_acquire_worker(arg->worker_id);
        for (unsigned i = 0; i < 64; ++i)
            kova_obs_emit(KOVA_OBS_EV_TASK_PARK, 0, arg->worker_id, 0, ++seq, i);
    }
}

#ifdef _WIN32
static DWORD WINAPI kova_obs_close_race_worker(LPVOID raw) {
    kova_obs_close_race_loop((kova_obs_close_race_arg_t *)raw);
    return 0;
}
#else
static void *kova_obs_close_race_worker(void *raw) {
    kova_obs_close_race_loop((kova_obs_close_race_arg_t *)raw);
    return NULL;
}
#endif

static void kova_obs_check_concurrent_close_and_emit(void) {
    /* Clear KOVA_OBS_RING_SLOTS so each reset uses the compact default ring. */
#ifdef _WIN32
    _putenv_s("KOVA_OBS_RING_SLOTS", "");
#else
    unsetenv("KOVA_OBS_RING_SLOTS");
#endif
    kova_obs_ring_test_reset();
    atomic_bool stop = false;
    enum { WORKERS = 4, ROUNDS = 240 };
    kova_obs_close_race_arg_t args[WORKERS];
#ifdef _WIN32
    HANDLE threads[WORKERS];
#else
    pthread_t threads[WORKERS];
#endif
    for (unsigned i = 0; i < WORKERS; ++i) {
        args[i].worker_id = i;
        args[i].stop = &stop;
#ifdef _WIN32
        threads[i] = CreateThread(NULL, 0, kova_obs_close_race_worker, &args[i], 0, NULL);
        assert(threads[i] != NULL);
#else
        assert(pthread_create(&threads[i], NULL, kova_obs_close_race_worker, &args[i]) == 0);
#endif
    }
    for (unsigned r = 0; r < ROUNDS; ++r) {
        (void)kova_obs_ring_acquire_worker(WORKERS + (r & 1u));
        kova_obs_emit(KOVA_OBS_EV_TASK_PARK, 0, r, 0, r, 0);
        if (r & 1u)
            kova_obs_ring_shutdown();
        else
            kova_obs_ring_test_reset();
    }
    atomic_store_explicit(&stop, true, memory_order_release);
    for (unsigned i = 0; i < WORKERS; ++i) {
#ifdef _WIN32
        assert(WaitForSingleObject(threads[i], INFINITE) == WAIT_OBJECT_0);
        CloseHandle(threads[i]);
#else
        assert(pthread_join(threads[i], NULL) == 0);
#endif
    }
    kova_obs_ring_test_reset();
    assert(!kova_obs_ring_mapped_bytes());
}

static void kova_obs_check_shutdown_idempotency_and_conservation(void) {
    kova_obs_ring_test_reset();
    assert(kova_obs_ring_init(99, NULL));
    const kova_obs_ring_header_t *h0 = kova_obs_ring_acquire_worker(0);
    const kova_obs_ring_header_t *h1 = kova_obs_ring_acquire_worker(1);
    assert(h0 && h1);
    const uint32_t cap = h0->slot_count;
    assert(cap == KOVA_OBS_RING_DEFAULT_SLOTS);

    /* Migrate writes across worker 0 and worker 1 past wraparound; enforce conservation! */
    const unsigned total_w0 = cap + 37u;
    const unsigned total_w1 = 25u;
    assert(kova_obs_ring_acquire_worker(0) == h0);
    for (unsigned i = 0; i < total_w0; ++i)
        kova_obs_emit(KOVA_OBS_EV_TASK_PARK, 0, i + 1u, 0, i, 1);
    assert(kova_obs_ring_acquire_worker(1) == h1);
    for (unsigned i = 0; i < total_w1; ++i)
        kova_obs_emit(KOVA_OBS_EV_TASK_UNPARK, 0, i + 1u, 0, i, 1);

    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 4096};
    assert(kova_obs_ring_read_worker_snapshot(0, &snap));
    assert(snap.header.next_seq == total_w0);
    assert(snap.count + snap.header.dropped_events == snap.header.next_seq);
    assert(kova_obs_ring_read_worker_snapshot(1, &snap));
    assert(snap.header.next_seq == total_w1);
    assert(snap.count == total_w1 && snap.header.dropped_events == 0);

    /* Repeated shutdown must be strictly idempotent (zero double-free) and reject late commits! */
    kova_obs_ring_shutdown();
    kova_obs_ring_shutdown();
    kova_obs_ring_shutdown();
    assert(kova_obs_ring_mapped_bytes() == 0);
    /* Late commit after shutdown must silently drop without crashing or remapping. */
    kova_obs_emit(KOVA_OBS_EV_TASK_PARK, 0, 777, 0, 1, 2);
    assert(kova_obs_ring_mapped_bytes() == 0);
    assert(!kova_obs_ring_read_worker_snapshot(0, &snap));
    kova_obs_ring_test_reset();
}

int main(int argc, char **argv) {
    if (argc == 2 && !strcmp(argv[1], "--emit")) {
        assert(!kova_obs_ring_mapped_bytes());
        kova_obs_emit_compile_cache_stat(123, UINT64_MAX);
        assert(kova_obs_ring_mapped_bytes());
        return 0;
    }
    assert(sizeof(kova_obs_ring_header_t) == 128);
    // Exact field offsets are checked by the public header in every build.
    assert(sizeof(kova_obs_record_t) == 32 && _Alignof(kova_obs_record_t) == 8);
#ifdef _WIN32
    _putenv_s("KOVA_OBS_RING_SLOTS", "");
#else
    unsetenv("KOVA_OBS_RING_SLOTS");
    kova_obs_check_dump(argv[0]);
    kova_obs_check_abrupt_exit();
#ifdef __linux__
    kova_obs_check_linux_storage_reservation();
#endif
#endif
    kova_obs_check_epoch();
    assert(kova_obs_ring_init(42, NULL));
    assert(kova_obs_ring_mapped_bytes() == 0);
    const kova_obs_ring_header_t *h = kova_obs_ring_acquire_worker(789);
    assert(h && h->slot_count == 4092 && !((uintptr_t)h % 64));
    kova_obs_check_image(h);
    assert(kova_obs_ring_mapped_bytes() == 131072);
    assert(!memcmp(h->magic, "KOBS", 4) && h->abi_major == 2 && h->abi_minor == 0);
    assert(h->registry_version == 2 && h->header_bytes == 128 && h->slot_bytes == 32);
    assert(h->origin_ticks && h->origin_unix_ns && h->ticks_per_second == 1000000000);
    for (unsigned i = 0; i < 4100; ++i)
        kova_obs_emit(KOVA_OBS_EV_TASK_UNPARK, 0x1234, i, 33, UINT64_MAX, UINT64_MAX);
    kova_obs_decoded_snapshot_t snap = {.slots = kova_obs_slots, .capacity = 2};
    assert(kova_obs_ring_read_worker_snapshot(789, &snap));
    assert(snap.count == 2 && snap.slots[0].task_id == 4098 && h->dropped_events == 9);
    char path[4096];
    strcpy(path, kova_obs_ring_worker_path(789));
    assert(!kova_obs_ring_decode_file(path, &snap));
    kova_obs_freeze_summary_t summary;
    assert(kova_obs_ring_freeze(12, 93, &summary));
    assert(summary.workers == 1 && summary.retained == 4091 && summary.dropped == 10);
    kova_obs_emit(1, 1, 0, 0, 0, 0);
    assert(h->next_seq == 4101 && !kova_obs_ring_acquire_worker(99));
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
    for (unsigned count = 4092; count <= 16384; count += 12292) {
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
    kova_obs_check_concurrent_close_and_emit();
    kova_obs_check_shutdown_idempotency_and_conservation();
    return 0;
}
