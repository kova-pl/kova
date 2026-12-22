#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#include "log_export.h"
#include "keel/runtime/rt_internal.h"
#include "carrier_heartbeat.h"
#include "rt_stackless_internal.h"

#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#if !defined(_WIN32)
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <unistd.h>
#endif

typedef struct {
    _Atomic uint32_t claim;
    _Atomic uint64_t sequence, dropped;
    uint32_t head, count;
    bool manual, stopping;
    keel_obs_log_record_t queue[KEEL_LOG_EXPORT_CAPACITY];
    uint8_t *report_payload[KEEL_LOG_EXPORT_CAPACITY];
    uint64_t report_length[KEEL_LOG_EXPORT_CAPACITY];
    uint8_t *current_report;
    uint64_t current_report_length;
} log_state_t;

_Static_assert(offsetof(log_state_t, sequence) == 8 && offsetof(log_state_t, dropped) == 16 &&
               offsetof(log_state_t, head) == 24 && offsetof(log_state_t, count) == 28 &&
               offsetof(log_state_t, manual) == 32 && offsetof(log_state_t, stopping) == 33 &&
               offsetof(log_state_t, queue) == 40 &&
               offsetof(log_state_t, report_payload) == 321576 &&
               offsetof(log_state_t, report_length) == 322600 &&
               offsetof(log_state_t, current_report) == 323624 &&
               offsetof(log_state_t, current_report_length) == 323632, "native log state layout");
static log_state_t state;
static keel_os_thread_t worker;
static bool worker_started;
#if defined(_WIN32)
static HANDLE wake;
#else
static int wake[2] = {-1, -1};
static pid_t owner_pid;
#endif

void keel_obs_log_stop(void);
void keel_obs_log_drain(char *line, keel_obs_log_record_t *scratch);

void *keel_obs_log_pal_state(void) { return &state; }

uint32_t keel_obs_log_pal_site(void) {
    return atomic_load_explicit(&keel_carrier_hb128_current()->last_site_id, memory_order_relaxed);
}

void keel_obs_log_pal_flight(keel_obs_log_anchor_t anchor) {
#if defined(__linux__)
    keel_obs_flight_log_anchor(&anchor);
#else
    (void)anchor;
#endif
}

void keel_obs_log_pal_notify(void) {
#if defined(_WIN32)
    if (wake) SetEvent(wake);
#else
    if (wake[1] < 0) return;
    const char ready = 1;
    while (write(wake[1], &ready, 1) < 0 && errno == EINTR) {}
#endif
}

bool keel_obs_log_pal_wait(void) {
#if defined(_WIN32)
    return wake && WaitForSingleObject(wake, INFINITE) == WAIT_OBJECT_0;
#else
    struct pollfd ready = {.fd = wake[0], .events = POLLIN};
    int result;
    do { result = poll(&ready, 1, -1); } while (result < 0 && errno == EINTR);
    if (result <= 0 || !(ready.revents & POLLIN)) return false;
    char notifications[64];
    ssize_t consumed;
    do { consumed = read(wake[0], notifications, sizeof(notifications)); }
    while (consumed < 0 && errno == EINTR);
    return consumed > 0;
#endif
}

void keel_obs_log_pal_write(const void *data, size_t len) {
    if (fwrite(data, 1, len, stderr) == len) (void)fflush(stderr);
}

static void drain(void *unused) {
    (void)unused;
#if !defined(_WIN32)
    sigset_t blocked;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGPIPE);
    pthread_sigmask(SIG_BLOCK, &blocked, NULL);
#endif
    char line[17 * (128 * 6 + 8) + 256];
    keel_obs_log_record_t scratch;
    keel_obs_log_drain(line, &scratch);
}

static void shutdown_log(void) {
#if !defined(_WIN32)
    if (owner_pid != getpid()) return;
#endif
    keel_obs_log_stop();
    if (worker_started) keel_os_thread_join(worker);
    else drain(NULL);
#if defined(_WIN32)
    if (wake) CloseHandle(wake);
#else
    if (wake[0] >= 0) close(wake[0]);
    if (wake[1] >= 0) close(wake[1]);
#endif
}

#if defined(_MSC_VER) && !defined(__clang__)
static void __cdecl start_log(void);
#pragma section(".CRT$XCU", read)
__declspec(allocate(".CRT$XCU")) void (__cdecl* const keel_log_initializer)(void) = start_log;
#else
__attribute__((constructor))
#endif
static void start_log(void) {
#if !defined(_WIN32)
    owner_pid = getpid();
#endif
    if (atexit(shutdown_log) != 0) return;
#if defined(_WIN32)
    wake = CreateEventW(NULL, FALSE, FALSE, NULL);
    if (!wake) return;
#else
    if (pipe(wake) != 0) return;
    if (fcntl(wake[0], F_SETFD, FD_CLOEXEC) == -1 ||
        fcntl(wake[1], F_SETFD, FD_CLOEXEC) == -1 ||
        fcntl(wake[1], F_SETFL, O_NONBLOCK) == -1) {
        close(wake[0]);
        close(wake[1]);
        wake[0] = wake[1] = -1;
        return;
    }
#endif
    worker_started = keel_os_thread_start(&worker, drain, NULL);
}
