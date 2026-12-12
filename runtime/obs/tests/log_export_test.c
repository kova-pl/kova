// POSIX: link against the native keel_rt and kova_rt_core archives.
#define _POSIX_C_SOURCE 200809L
#include "../../native/log_export.h"

#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static void pause_drain(void) {
    const struct timespec delay = {.tv_nsec = 1000000};
    nanosleep(&delay, NULL);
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
}
