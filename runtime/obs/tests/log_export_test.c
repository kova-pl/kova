// POSIX: link against the native keel_rt and kova_rt_core archives.
#define _POSIX_C_SOURCE 200809L
#include "../../native/log_export.h"

#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static void pause_drain(void) {
    const struct timespec delay = {.tv_nsec = 1000000};
    nanosleep(&delay, NULL);
}

typedef struct {
    atomic_bool stop;
} poll_contention_t;

static void* poll_contention_worker(void* raw) {
    poll_contention_t* state = raw;
    while (!atomic_load_explicit(&state->stop, memory_order_relaxed)) {
        (void)keel_obs_log_poll();
    }
    return NULL;
}


extern void keel_obs_log_stop(void);
extern void keel_obs_log_pal_notify(void);

static bool check_post_shutdown_fd_reuse;

__attribute__((destructor))
static void verify_no_write_to_reused_fd_after_shutdown(void) {
    if (!check_post_shutdown_fd_reuse) return;
    /* shutdown_log() ran during exit() atexit processing and closed wake[0..1].
     * Opening a new pipe reuses those fd slots; repeated stop/notify must write 0 bytes. */
    int probe[2];
    assert(pipe(probe) == 0);
    assert(fcntl(probe[0], F_SETFL, O_NONBLOCK) == 0);
    keel_obs_log_stop();
    keel_obs_log_pal_notify();
    char buf[8];
    ssize_t n = read(probe[0], buf, sizeof(buf));
    assert(n == -1 && (errno == EAGAIN || errno == EWOULDBLOCK));
    close(probe[0]);
    close(probe[1]);
}

int main(void) {
    FILE* output = tmpfile();
    assert(output && dup2(fileno(output), STDERR_FILENO) >= 0);
    const char expected[] = "{\"level\":\"warn\",\"msg\":\"ready\",\"fields\":{\"count\":7}}\n";
    keel_obs_log_record_t record = {
        .anchor.severity = 2, .message = {.len = 5, .bytes = "ready"},
        .field_count = 1, .fields = {{.kind = 1, .number = 7, .key = {.len = 5, .bytes = "count"}}},
    };
    for (unsigned i = 0; i <= KEEL_LOG_EXPORT_CAPACITY; ++i) {
        unsigned attempts = 0;
        while (!keel_obs_log_submit(record, KEEL_LOG_EXPORT_CAPACITY).depth) {
            assert(++attempts < 3000);
            pause_drain();
        }
    }
    const off_t expected_size = (sizeof(expected) - 1) * (KEEL_LOG_EXPORT_CAPACITY + 1);
    struct stat stats;
    for (unsigned i = 0; ; ++i) {
        assert(fstat(fileno(output), &stats) == 0 && i < 3000);
        if (stats.st_size >= expected_size) break;
        pause_drain();
    }
    char line[sizeof(expected)] = {0};
    assert(pread(fileno(output), line, sizeof(line) - 1, 0) == sizeof(line) - 1);
    assert(strcmp(line, expected) == 0);

    keel_obs_log_set_manual_polling(true);
    unsigned attempts = 0;
    while (!keel_obs_log_submit(record, KEEL_LOG_EXPORT_CAPACITY).depth) {
        assert(++attempts < 3000);
        pause_drain();
    }
    keel_obs_log_record_t received;
    attempts = 0;
    do {
        received = keel_obs_log_poll();
        assert(++attempts < 3000);
    } while (!received.anchor.log_seq);
    assert(received.fields[0].number == 7);
    assert(fstat(fileno(output), &stats) == 0 && stats.st_size == expected_size);
    keel_obs_log_set_manual_polling(false);
    fclose(output);

    /* A drain thread must not turn transient lock contention into a drop. */
    keel_obs_log_set_manual_polling(true);
    while (keel_obs_log_poll().anchor.log_seq) {}
    poll_contention_t contention;
    atomic_init(&contention.stop, false);
    pthread_t poller;
    assert(pthread_create(&poller, NULL, poll_contention_worker, &contention) == 0);
    for (unsigned i = 0; i < 4096; ++i) {
        const keel_obs_log_submit_t submitted =
            keel_obs_log_submit(record, 1);
        assert(submitted.depth == 1);
        (void)keel_obs_log_poll();
    }
    atomic_store_explicit(&contention.stop, true, memory_order_relaxed);
    assert(pthread_join(poller, NULL) == 0);
    keel_obs_log_set_manual_polling(false);
    check_post_shutdown_fd_reuse = true;
}
