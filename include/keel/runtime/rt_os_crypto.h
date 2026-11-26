#pragma once

#include "keel/runtime/rt_io.h"

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KEEL_OS_ERROR = -1,
    KEEL_OS_INVALID = -2,
    KEEL_OS_BUSY = -3,
    KEEL_OS_CANCELED = -4,
    KEEL_OS_CLOSED = -5,
};

/* One process-wide watcher and one in-flight wait. A positive handle is a
 * generation token. Close restores the previous handlers and wakes a waiter.
 * Wait returns a signal number, zero at its deadline, or a negative status. */
int64_t keel_signal_watch_shutdown(void);
int64_t keel_signal_wait(int64_t watcher, uint64_t deadline_ns, keel_cancel_state_t* cancel);
int64_t keel_signal_wait_current(int64_t watcher, int64_t deadline_ns);
int32_t keel_signal_notify_test(int32_t sig);
int32_t keel_signal_trigger_for_test(int64_t watcher, int32_t sig);
void keel_signal_close(int64_t watcher);


typedef struct {
    uint8_t* data;
    size_t len;
    size_t capacity;
} keel_process_bytes_t;

typedef struct {
    int64_t exit_code;
    int32_t signal_num; /* Zero on normal exit. */
    bool timed_out;
    keel_process_bytes_t stdout_bytes;
    keel_process_bytes_t stderr_bytes;
} keel_process_output_t;

/* argv is NULL-terminated. The child inherits the environment, with stdin
 * connected to the null device. The timeout is relative, zero = unlimited.
 * max_bytes is shared by both streams. Data beyond it is drained and dropped.
 * On success, release the captured output with keel_process_output_destroy. */
int32_t keel_process_run(const char* const argv[], size_t max_bytes, uint64_t timeout_ns,
                         keel_cancel_state_t* cancel, keel_process_output_t* output);
void keel_process_output_destroy(keel_process_output_t* output);

/* Keel FFI builder. String slots are copied and reject embedded NUL bytes. */
int64_t keel_process_capture_create(int64_t argc);
int32_t keel_process_capture_arg(int64_t handle, int64_t index, const char* arg, int64_t length);
int32_t keel_process_capture_run(int64_t handle, int64_t max_bytes, int64_t timeout_ns);
int64_t keel_process_capture_length(int64_t handle, int32_t stream);
int64_t keel_process_capture_copy(int64_t handle, int32_t stream, int64_t buffer);
int64_t keel_process_capture_exit_code(int64_t handle);
int32_t keel_process_capture_signal(int64_t handle);
int32_t keel_process_capture_timed_out(int64_t handle);
void keel_process_capture_destroy(int64_t handle);

#ifdef __cplusplus
}
#endif
