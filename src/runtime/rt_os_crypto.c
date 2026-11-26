#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "keel/runtime/rt_os_crypto.h"
#include "keel/runtime/rt_internal.h"

#include <signal.h>
#include <stdatomic.h>

#if defined(_WIN32)
#include <ws2tcpip.h>
typedef SOCKET signal_fd_t;
#define SIGNAL_INVALID INVALID_SOCKET
#else
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <unistd.h>
typedef int signal_fd_t;
#define SIGNAL_INVALID (-1)
#endif

/* The handler may execute on any thread. Its atomic operations must compile
 * to lock-free instructions, including on the POSIX signal path. */
_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "lock-free signal references");
#if defined(_WIN32)
_Static_assert(ATOMIC_POINTER_LOCK_FREE == 2, "lock-free signal socket");
#endif
static _Atomic(signal_fd_t) signal_writer = SIGNAL_INVALID;
static atomic_uint signal_writers;

static struct {
    int64_t generation;
    signal_fd_t reader;
    bool active;
    bool waiting;
#if !defined(_WIN32)
    struct sigaction saved_int;
    struct sigaction saved_term;
#endif
} signal_watch = { .reader = SIGNAL_INVALID };

#if defined(_WIN32)
static SRWLOCK signal_gate = SRWLOCK_INIT;
static void signal_lock(void) { AcquireSRWLockExclusive(&signal_gate); }
static void signal_unlock(void) { ReleaseSRWLockExclusive(&signal_gate); }

static void signal_close_raw(signal_fd_t fd) { closesocket(fd); }

static bool signal_endpoints(signal_fd_t ends[2]) {
    SOCKET listener = INVALID_SOCKET;
    struct sockaddr_in address = { .sin_family = AF_INET };
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int size = sizeof(address);
    WSADATA data;
    if (WSAStartup(MAKEWORD(2, 2), &data) != 0) return false;
    listener = WSASocketW(AF_INET, SOCK_STREAM, IPPROTO_TCP, NULL, 0, WSA_FLAG_NO_HANDLE_INHERIT);
    ends[1] = WSASocketW(AF_INET, SOCK_STREAM, IPPROTO_TCP, NULL, 0, WSA_FLAG_NO_HANDLE_INHERIT);
    bool ok = false;
    if (listener == INVALID_SOCKET || ends[1] == INVALID_SOCKET ||
        bind(listener, (struct sockaddr*)&address, size) != 0 || listen(listener, 1) != 0 ||
        getsockname(listener, (struct sockaddr*)&address, &size) != 0 ||
        connect(ends[1], (struct sockaddr*)&address, size) != 0) goto done;

    struct sockaddr_in peer;
    size = sizeof(peer);
    ends[0] = accept(listener, (struct sockaddr*)&peer, &size);
    if (ends[0] == INVALID_SOCKET ||
        !SetHandleInformation((HANDLE)ends[0], HANDLE_FLAG_INHERIT, 0)) goto done;
    size = sizeof(address);
    if (getsockname(ends[1], (struct sockaddr*)&address, &size) != 0 ||
        peer.sin_addr.s_addr != address.sin_addr.s_addr || peer.sin_port != address.sin_port) goto done;
    u_long enable = 1;
    ok = ioctlsocket(ends[0], FIONBIO, &enable) == 0 && ioctlsocket(ends[1], FIONBIO, &enable) == 0;
done:
    if (listener != INVALID_SOCKET) closesocket(listener);
    if (!ok) {
        if (ends[0] != INVALID_SOCKET) closesocket(ends[0]);
        if (ends[1] != INVALID_SOCKET) closesocket(ends[1]);
        WSACleanup();
    }
    return ok;
}
#else
static pthread_mutex_t signal_gate = PTHREAD_MUTEX_INITIALIZER;
static void signal_lock(void) { pthread_mutex_lock(&signal_gate); }
static void signal_unlock(void) { pthread_mutex_unlock(&signal_gate); }

static bool make_pipe(int ends[2], bool nonblocking_writer) {
#if defined(__linux__)
    if (pipe2(ends, O_CLOEXEC) != 0) return false;
#else
    if (pipe(ends) != 0) return false;
    for (int i = 0; i < 2; ++i) {
        if (fcntl(ends[i], F_SETFD, FD_CLOEXEC) < 0) goto fail;
    }
#endif
    /* Keep spawn's dup2 sources distinct from stdin, stdout and stderr. */
    for (int i = 0; i < 2; ++i) {
        if (ends[i] < 3) {
            int fd = fcntl(ends[i], F_DUPFD_CLOEXEC, 3);
            if (fd < 0) goto fail;
            close(ends[i]);
            ends[i] = fd;
        }
    }
    int flags = fcntl(ends[0], F_GETFL);
    if (flags < 0 || fcntl(ends[0], F_SETFL, flags | O_NONBLOCK) < 0) goto fail;
    if (nonblocking_writer) {
        flags = fcntl(ends[1], F_GETFL);
        if (flags < 0 || fcntl(ends[1], F_SETFL, flags | O_NONBLOCK) < 0) goto fail;
    }
    return true;
fail:
    close(ends[0]);
    close(ends[1]);
    ends[0] = ends[1] = -1;
    return false;
}

static void signal_close_raw(signal_fd_t fd) { close(fd); }
static bool signal_endpoints(signal_fd_t ends[2]) { return make_pipe(ends, true); }
#endif

static int32_t signal_enqueue(int sig) {
    unsigned char byte = (unsigned char)sig;
    /* Writers that can see the old fd must leave before close recycles it. */
    atomic_fetch_add(&signal_writers, 1);
    signal_fd_t fd = atomic_load(&signal_writer);
    int32_t result = KEEL_OS_CLOSED;
    if (fd != SIGNAL_INVALID) {
#if defined(_WIN32)
        int n = send(fd, (const char*)&byte, 1, 0);
        result = n == 1 || WSAGetLastError() == WSAEWOULDBLOCK ? 0 : KEEL_OS_ERROR;
#else
        ssize_t n;
        do { n = write(fd, &byte, 1); } while (n < 0 && errno == EINTR);
        result = n == 1 || errno == EAGAIN ? 0 : KEEL_OS_ERROR;
#endif
    }
    atomic_fetch_sub(&signal_writers, 1);
    return result;
}

#if defined(_WIN32)
static BOOL WINAPI console_handler(DWORD event) {
    int sig;
    switch (event) {
        case CTRL_C_EVENT: sig = SIGINT; break;
        case CTRL_BREAK_EVENT:
        case CTRL_CLOSE_EVENT:
        case CTRL_LOGOFF_EVENT:
        case CTRL_SHUTDOWN_EVENT: sig = SIGTERM; break;
        default: return FALSE;
    }
    int saved = WSAGetLastError();
    bool handled = signal_enqueue(sig) == 0;
    WSASetLastError(saved);
    return handled;
}

static bool signal_install(void) { return SetConsoleCtrlHandler(console_handler, TRUE) != 0; }
static void signal_uninstall(void) { SetConsoleCtrlHandler(console_handler, FALSE); }
#else
static void shutdown_handler(int sig) {
    int saved = errno;
    signal_enqueue(sig);
    errno = saved;
}

static bool signal_install(void) {
    struct sigaction action = { .sa_handler = shutdown_handler, .sa_flags = SA_RESTART };
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGINT, &action, &signal_watch.saved_int) != 0) return false;
    if (sigaction(SIGTERM, &action, &signal_watch.saved_term) == 0) return true;
    sigaction(SIGINT, &signal_watch.saved_int, NULL);
    return false;
}

static void signal_uninstall(void) {
    sigaction(SIGTERM, &signal_watch.saved_term, NULL);
    sigaction(SIGINT, &signal_watch.saved_int, NULL);
}
#endif

/* Call under the gate after uninstalling (or rolling back) the OS handler. */
static void signal_stop_writes(void) {
    signal_fd_t writer = atomic_exchange(&signal_writer, SIGNAL_INVALID);
    while (atomic_load(&signal_writers)) {
#if defined(_WIN32)
        SwitchToThread();
#else
        sched_yield();
#endif
    }
#if defined(_WIN32)
    shutdown(writer, SD_SEND);
#endif
    signal_close_raw(writer);
}

static void signal_retire_reader(void) {
    keel_reactor_close_fd(keel_default_reactor(), (intptr_t)signal_watch.reader);
    signal_watch.reader = SIGNAL_INVALID;
#if defined(_WIN32)
    WSACleanup();
#endif
}

int64_t keel_signal_watch_shutdown(void) {
    if (!keel_default_reactor()) return KEEL_OS_ERROR;
    signal_lock();
    if (signal_watch.reader != SIGNAL_INVALID) {
        signal_unlock();
        return KEEL_OS_BUSY;
    }
    signal_fd_t ends[2] = { SIGNAL_INVALID, SIGNAL_INVALID };
    if (!signal_endpoints(ends)) {
        signal_unlock();
        return KEEL_OS_ERROR;
    }
    signal_watch.reader = ends[0];
    atomic_store(&signal_writer, ends[1]);
    if (!signal_install()) {
        signal_stop_writes();
        signal_retire_reader();
        signal_unlock();
        return KEEL_OS_ERROR;
    }
    signal_watch.active = true;
    signal_watch.generation = signal_watch.generation == INT64_MAX ? 1 : signal_watch.generation + 1;
    int64_t handle = signal_watch.generation;
    signal_unlock();
    return handle;
}

int32_t keel_signal_notify_test(int32_t sig) {
    if (sig != SIGINT && sig != SIGTERM) return KEEL_OS_INVALID;
    return signal_enqueue(sig);
}

int32_t keel_signal_trigger_for_test(int64_t watcher, int32_t sig) {
    signal_lock();
    int32_t status = signal_watch.active && signal_watch.generation == watcher
        ? keel_signal_notify_test(sig) : KEEL_OS_CLOSED;
    signal_unlock();
    return status;
}

int64_t keel_signal_wait(int64_t watcher, uint64_t deadline_ns, keel_cancel_state_t* cancel) {
    signal_lock();
    if (!signal_watch.active || signal_watch.generation != watcher) {
        signal_unlock();
        return KEEL_OS_CLOSED;
    }
    if (signal_watch.waiting) {
        signal_unlock();
        return KEEL_OS_BUSY;
    }
    signal_watch.waiting = true;
    signal_fd_t reader = signal_watch.reader;
    signal_unlock();

    int64_t result;
    for (;;) {
        keel_io_err_t io = keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)reader,
                                                KEEL_REACTOR_READ, cancel, deadline_ns);
        if (io == KEEL_IO_WOULD_BLOCK) {
            result = cancel && cancel->deadline_ns > 0 &&
                (!deadline_ns || (uint64_t)cancel->deadline_ns < deadline_ns) ? KEEL_OS_CANCELED : 0;
            break;
        }
        if (io != KEEL_IO_OK) {
            result = io == KEEL_IO_CANCELED ? KEEL_OS_CANCELED : KEEL_OS_ERROR;
            break;
        }
        unsigned char byte;
#if defined(_WIN32)
        int n = recv(reader, (char*)&byte, 1, 0);
        if (n < 0 && WSAGetLastError() == WSAEWOULDBLOCK) continue;
#else
        ssize_t n = read(reader, &byte, 1);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) continue;
#endif
        result = n == 1 ? byte : n == 0 ? KEEL_OS_CLOSED : KEEL_OS_ERROR;
        break;
    }

    signal_lock();
    signal_watch.waiting = false;
    if (!signal_watch.active) {
        signal_retire_reader();
        result = KEEL_OS_CLOSED;
    }
    signal_unlock();
    return result;
}

int64_t keel_signal_wait_current(int64_t watcher, int64_t deadline_ns) {
    if (deadline_ns < 0) return KEEL_OS_INVALID;
    return keel_signal_wait(watcher, (uint64_t)deadline_ns, keel_cancel_current());
}

void keel_signal_close(int64_t watcher) {
    signal_lock();
    if (signal_watch.active && signal_watch.generation == watcher) {
        signal_watch.active = false;
        signal_uninstall();
        signal_stop_writes();
        if (!signal_watch.waiting) signal_retire_reader();
    }
    signal_unlock();
}
