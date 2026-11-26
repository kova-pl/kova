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

#ifdef __cplusplus
}
#endif
