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
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_internal.h"
#include "rt_atomic.h"

#include <inttypes.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <wchar.h>
#include <ws2tcpip.h>
typedef SOCKET signal_fd_t;
#define SIGNAL_INVALID INVALID_SOCKET
#else
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <spawn.h>
#include <sys/wait.h>
#include <unistd.h>
#if defined(__linux__)
#include <sys/random.h>
#endif
typedef int signal_fd_t;
#define SIGNAL_INVALID (-1)
#endif

/* The handler may execute on any thread. Its atomic operations must compile
 * to lock-free instructions, including on the POSIX signal path. */
_Static_assert(KEEL_ATOMIC_ALWAYS_LOCK_FREE(unsigned int, ATOMIC_INT_LOCK_FREE),
               "lock-free signal references");
#if defined(_WIN32)
_Static_assert(KEEL_ATOMIC_ALWAYS_LOCK_FREE(signal_fd_t, ATOMIC_POINTER_LOCK_FREE),
               "lock-free signal socket");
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

typedef struct {
#if defined(_WIN32)
    HANDLE child;
    HANDLE readers[2];
#else
    pid_t child;
    int readers[2];
#endif
    bool exited;
} process_t;

#define PROCESS_WAIT_SLICE_NS UINT64_C(2000000)

static uint64_t deadline_after(uint64_t now, uint64_t interval) {
    return interval > UINT64_MAX - now ? UINT64_MAX : now + interval;
}

#if defined(_WIN32)
#define INVALID_READER NULL

/* Quote every argument according to the Windows C runtime argv rules:
 * backslashes are doubled before a quote or the closing delimiter. */
static bool append_windows_arg(wchar_t* line, size_t* used, const wchar_t* arg) {
    size_t at = *used;
    if (at + 4 > 32767) return false;
    if (at != 0) line[at++] = L' ';
    line[at++] = L'"';
    while (*arg) {
        size_t slashes = 0;
        while (*arg == L'\\') { ++slashes; ++arg; }
        if (*arg == L'"' || *arg == L'\0') slashes *= 2;
        if (*arg == L'"') ++slashes;
        if (at + slashes + 4 > 32767) return false;
        while (slashes > 0) { line[at++] = L'\\'; --slashes; }
        if (*arg) line[at++] = *arg++;
    }
    line[at++] = L'"';
    line[at] = L'\0';
    *used = at;
    return true;
}

static wchar_t* process_widen(const char* text) {
    int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, -1, NULL, 0);
    if (length < 1 || length > 32767) return NULL;
    wchar_t* wide = malloc((size_t)length * sizeof(*wide));
    if (wide && MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, -1, wide, length) == 0) {
        free(wide);
        return NULL;
    }
    return wide;
}

static bool process_start(process_t* process, const char* const argv[], const char* directory) {
    STARTUPINFOEXW startup = {0};
    startup.StartupInfo.cb = sizeof(startup);
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    PROCESS_INFORMATION info;
    SECURITY_ATTRIBUTES inherit = { sizeof(inherit), NULL, TRUE };
    HANDLE child_io[3] = { INVALID_HANDLE_VALUE, NULL, NULL };
    SIZE_T attr_size = 0;
    bool attr_ready = false;
    bool started = false;
    wchar_t* line = malloc(32767 * sizeof(*line));
    wchar_t* program = process_widen(argv[0]);
    wchar_t* cwd = directory ? process_widen(directory) : NULL;
    wchar_t* executable = malloc(32768 * sizeof(*executable));
    if (!line || !program || !executable || (directory && !cwd) || wcschr(program, L'"')) goto done;
    wchar_t* filename = NULL;
    DWORD resolved = SearchPathW(NULL, program, L".exe", 32768, executable, &filename);
    if (resolved == 0 || resolved >= 32768 || !filename) goto done;
    const wchar_t* extension = wcsrchr(filename, L'.');
    if (!extension || (_wcsicmp(extension, L".exe") != 0 && _wcsicmp(extension, L".com") != 0))
        goto done;
    size_t used = 0;
    for (size_t i = 0; argv[i]; ++i) {
        wchar_t* arg = process_widen(argv[i]);
        bool ok = arg && append_windows_arg(line, &used, arg);
        free(arg);
        if (!ok) goto done;
    }

    child_io[0] = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                             &inherit, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (child_io[0] == INVALID_HANDLE_VALUE) goto done;
    for (int i = 0; i < 2; ++i) {
        if (!CreatePipe(&process->readers[i], &child_io[i + 1], &inherit, 0) ||
            !SetHandleInformation(process->readers[i], HANDLE_FLAG_INHERIT, 0)) goto done;
    }

    InitializeProcThreadAttributeList(NULL, 1, 0, &attr_size);
    startup.lpAttributeList = malloc(attr_size);
    if (!startup.lpAttributeList ||
        !InitializeProcThreadAttributeList(startup.lpAttributeList, 1, 0, &attr_size)) goto done;
    attr_ready = true;
    if (!UpdateProcThreadAttribute(startup.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                   child_io, sizeof(child_io), NULL, NULL)) goto done;
    startup.StartupInfo.hStdInput = child_io[0];
    startup.StartupInfo.hStdOutput = child_io[1];
    startup.StartupInfo.hStdError = child_io[2];
    started = CreateProcessW(executable, line, NULL, NULL, TRUE, EXTENDED_STARTUPINFO_PRESENT,
                             NULL, cwd, &startup.StartupInfo, &info) != 0;
    if (started) {
        process->child = info.hProcess;
        CloseHandle(info.hThread);
    }
done:
    if (attr_ready) DeleteProcThreadAttributeList(startup.lpAttributeList);
    free(startup.lpAttributeList);
    if (child_io[0] != INVALID_HANDLE_VALUE) CloseHandle(child_io[0]);
    for (int i = 1; i < 3; ++i) {
        if (child_io[i]) CloseHandle(child_io[i]);
    }
    free(executable);
    free(cwd);
    free(program);
    free(line);
    return started;
}

static int read_pipe(HANDLE pipe, uint8_t* buffer, size_t len) {
    DWORD pending;
    if (!PeekNamedPipe(pipe, NULL, 0, NULL, &pending, NULL)) {
        return GetLastError() == ERROR_BROKEN_PIPE ? 0 : -1;
    }
    if (pending == 0) return -2;
    DWORD read;
    if (!ReadFile(pipe, buffer, pending < len ? pending : (DWORD)len, &read, NULL)) {
        return GetLastError() == ERROR_BROKEN_PIPE ? 0 : -1;
    }
    return (int)read;
}

static void close_reader(keel_reactor_t* reactor, HANDLE reader) {
    (void)reactor;
    CloseHandle(reader);
}

static bool process_status(process_t* process, keel_process_output_t* output) {
    DWORD ready = WaitForSingleObject(process->child, 0);
    if (ready == WAIT_TIMEOUT) return true;
    DWORD code;
    if (ready != WAIT_OBJECT_0 || !GetExitCodeProcess(process->child, &code)) return false;
    process->exited = true;
    output->exit_code = code;
    return true;
}

static void process_terminate(process_t* process) { TerminateProcess(process->child, 1); }

#else
#define INVALID_READER (-1)

#if defined(__APPLE__)
#include <crt_externs.h>
#else
extern char** environ;
#endif

static bool process_start(process_t* process, const char* const argv[], const char* directory) {
    int pipes[2][2] = { {-1, -1}, {-1, -1} };
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attrs;
    bool actions_ready = false;
    bool attrs_ready = false;
    bool started = false;
    if (!make_pipe(pipes[0], false) || !make_pipe(pipes[1], false)) goto done;
    if (posix_spawn_file_actions_init(&actions) != 0) goto done;
    actions_ready = true;
#if defined(__APPLE__)
    // The standardized name requires macOS 26. Keep support for 14+.
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
#endif
    if (directory && posix_spawn_file_actions_addchdir_np(&actions, directory) != 0) goto done;
#if defined(__APPLE__)
#pragma clang diagnostic pop
#endif
    if (posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0) != 0)
        goto done;
    for (int i = 0; i < 2; ++i) {
        if (posix_spawn_file_actions_adddup2(&actions, pipes[i][1], STDOUT_FILENO + i) != 0) goto done;
    }
    if (posix_spawnattr_init(&attrs) != 0) goto done;
    attrs_ready = true;
    sigset_t unblocked, defaults;
    sigemptyset(&unblocked);
    sigemptyset(&defaults);
    sigaddset(&defaults, SIGINT);
    sigaddset(&defaults, SIGTERM);
    sigaddset(&defaults, SIGPIPE);
    short flags = POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF;
#if defined(__APPLE__)
    flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif
    if (posix_spawnattr_setsigmask(&attrs, &unblocked) != 0 ||
        posix_spawnattr_setsigdefault(&attrs, &defaults) != 0 ||
        posix_spawnattr_setflags(&attrs, flags) != 0) goto done;
#if defined(__APPLE__)
    char** env = *_NSGetEnviron();
#else
    char** env = environ;
#endif
    pid_t child;
    if (posix_spawnp(&child, argv[0], &actions, &attrs, (char* const*)argv, env) == 0) {
        process->child = child;
        started = true;
    }
done:
    if (attrs_ready) posix_spawnattr_destroy(&attrs);
    if (actions_ready) posix_spawn_file_actions_destroy(&actions);
    for (int i = 0; i < 2; ++i) {
        if (pipes[i][1] >= 0) close(pipes[i][1]);
        if (pipes[i][0] >= 0) process->readers[i] = pipes[i][0];
    }
    return started;
}

static int read_pipe(int pipe, uint8_t* buffer, size_t len) {
    ssize_t count = read(pipe, buffer, len);
    if (count >= 0) return (int)count;
    return errno == EAGAIN || errno == EINTR ? -2 : -1;
}

static void close_reader(keel_reactor_t* reactor, int reader) {
    keel_reactor_close_fd(reactor, reader);
}

static bool process_status(process_t* process, keel_process_output_t* output) {
    int status;
    pid_t child = waitpid(process->child, &status, WNOHANG);
    if (child == 0 || (child < 0 && errno == EINTR)) return true;
    if (child < 0) {
        // A host may reap children itself or set SIGCHLD to SIG_IGN.
        if (errno == ECHILD) process->exited = true;
        return false;
    }
    if (!WIFEXITED(status) && !WIFSIGNALED(status)) return true;
    process->exited = true;
    output->signal_num = WIFSIGNALED(status) ? WTERMSIG(status) : 0;
    output->exit_code = WIFEXITED(status) ? WEXITSTATUS(status) : -1;
    return true;
}

static void process_terminate(process_t* process) {
    while (kill(process->child, SIGKILL) < 0 && errno == EINTR) {}
}
#endif

static keel_io_err_t process_wait(keel_reactor_t* reactor, process_t* process,
                                  unsigned* turn, uint64_t until, keel_cancel_state_t* cancel) {
#if defined(_WIN32)
    (void)process;
    (void)turn;
#else
    // The reactor has a single-fd wait. Alternate the waited descriptor and
    // bound each wait while independently watching for child exit.
    unsigned chosen = (*turn)++ % 2;
    if (process->readers[chosen] < 0) chosen = 1 - chosen;
    int fd = process->readers[chosen];
    if (fd >= 0) return keel_reactor_wait_fd(reactor, fd, KEEL_REACTOR_READ, cancel, until);
#endif
    uint64_t now = keel_monotonic_now_ns();
    return keel_reactor_sleep_ns(reactor, until > now ? until - now : 0, cancel);
}

static bool process_append(keel_process_bytes_t* bytes, const uint8_t* data, size_t count,
                            size_t max_bytes) {
    if (count == 0) return true;
    size_t needed = bytes->len + count;
    if (needed > bytes->capacity) {
        size_t next = bytes->capacity < max_bytes / 2 ? bytes->capacity * 2 : max_bytes;
        if (next < needed) next = needed;
        uint8_t* storage = realloc(bytes->data, next);
        if (!storage) return false;
        bytes->data = storage;
        bytes->capacity = next;
    }
    memcpy(bytes->data + bytes->len, data, count);
    bytes->len = needed;
    return true;
}

void keel_process_output_destroy(keel_process_output_t* output) {
    if (!output) return;
    free(output->stdout_bytes.data);
    free(output->stderr_bytes.data);
    *output = (keel_process_output_t){0};
}

static int64_t process_reap_blocking(void* arg) {
    process_t* process = arg;
#if defined(_WIN32)
    WaitForSingleObject(process->child, INFINITE);
#else
    int status;
    while (waitpid(process->child, &status, 0) < 0 && errno == EINTR) {}
#endif
    return 0;
}

int32_t keel_process_run_at(const char* const argv[], const char* directory, size_t max_bytes,
                            uint64_t timeout_ns, keel_cancel_state_t* cancel, keel_process_output_t* output) {
    if (!argv || !argv[0] || !argv[0][0] || !output) return KEEL_OS_INVALID;
    *output = (keel_process_output_t){0};
    keel_reactor_t* reactor = keel_default_reactor();
    if (!reactor) return KEEL_OS_ERROR;
    if (cancel && keel_cancel_is_canceled(cancel)) return KEEL_OS_CANCELED;
    uint64_t started = keel_monotonic_now_ns();
    uint64_t deadline = timeout_ns ? deadline_after(started, timeout_ns) : 0;
    uint64_t cancel_deadline = cancel && cancel->deadline_ns > 0 ? (uint64_t)cancel->deadline_ns : 0;
    if (cancel_deadline && started >= cancel_deadline) return KEEL_OS_CANCELED;

    process_t process = { .readers = { INVALID_READER, INVALID_READER } };
    int32_t result = KEEL_OS_ERROR;
    if (!process_start(&process, argv, directory)) goto done;

    keel_process_bytes_t* streams[] = { &output->stdout_bytes, &output->stderr_bytes };
    size_t remaining = max_bytes;
    unsigned turn = 0;
    /* Single nonblocking owner for both streams. A ready stream gets one
     * chunk per round, so neither busy producer starves its sibling. */
    for (;;) {
        uint64_t now = keel_monotonic_now_ns();
        if ((cancel && keel_cancel_is_canceled(cancel)) ||
            (cancel_deadline && now >= cancel_deadline && (!deadline || cancel_deadline <= deadline))) {
            result = KEEL_OS_CANCELED;
            break;
        }
        if (deadline && now >= deadline && !output->timed_out) {
            output->timed_out = true;
            if (!process.exited) process_terminate(&process);
        }
        if (!process.exited && !process_status(&process, output)) break;

        bool progress = false;
        unsigned readers = 0;
        for (int i = 0; i < 2; ++i) {
            if (process.readers[i] == INVALID_READER) continue;
            uint8_t buffer[8192];
            int count = read_pipe(process.readers[i], buffer, sizeof(buffer));
            if (count == -1) goto done;
            if (count == 0 || (output->timed_out && count < 0)) {
                close_reader(reactor, process.readers[i]);
                process.readers[i] = INVALID_READER;
                continue;
            }
            ++readers;
            if (count < 0) continue;
            progress = true;
            size_t kept = (size_t)count < remaining ? (size_t)count : remaining;
            if (!process_append(streams[i], buffer, kept, max_bytes)) goto done;
            remaining -= kept;
        }
        // A descendant can keep writing after the direct child is killed.
        if (process.exited && (readers == 0 || output->timed_out)) {
            result = 0;
            break;
        }
        if (progress) {
            keel_coro_yield();
            continue;
        }
        uint64_t until = deadline_after(now, PROCESS_WAIT_SLICE_NS);
        if (!output->timed_out && deadline && deadline < until) until = deadline;
        keel_io_err_t io = process_wait(reactor, &process, &turn, until, cancel);
        if (io == KEEL_IO_CANCELED) {
            result = KEEL_OS_CANCELED;
            break;
        }
        if (io != KEEL_IO_OK && io != KEEL_IO_WOULD_BLOCK) break;
    }

done:
    for (int i = 0; i < 2; ++i) {
        if (process.readers[i] != INVALID_READER) close_reader(reactor, process.readers[i]);
    }
    if (process.child && !process.exited) {
        if (!output->timed_out) process_terminate(&process);
        keel_ffi_offload_blocking(process_reap_blocking, &process);
    }
#if defined(_WIN32)
    if (process.child) CloseHandle(process.child);
#endif
    if (result != 0) keel_process_output_destroy(output);
    return result;
}

int32_t keel_process_run(const char* const argv[], size_t max_bytes, uint64_t timeout_ns,
                         keel_cancel_state_t* cancel, keel_process_output_t* output) {
    return keel_process_run_at(argv, NULL, max_bytes, timeout_ns, cancel, output);
}

typedef struct {
    int64_t argc;
    char** argv;
    keel_process_output_t output;
} process_capture_t;

static process_capture_t* capture_from_handle(int64_t handle) {
    return (process_capture_t*)(intptr_t)handle;
}

int64_t keel_process_capture_create(int64_t argc) {
    if (argc <= 0 || (uint64_t)argc >= SIZE_MAX / sizeof(char*)) return 0;
    process_capture_t* capture = calloc(1, sizeof(*capture));
    if (!capture) return 0;
    capture->argc = argc;
    capture->argv = calloc((size_t)argc + 1, sizeof(*capture->argv));
    if (!capture->argv) {
        free(capture);
        return 0;
    }
    return (int64_t)(intptr_t)capture;
}

int32_t keel_process_capture_arg(int64_t handle, int64_t index, const char* arg, int64_t length) {
    process_capture_t* capture = capture_from_handle(handle);
    if (!capture || index < 0 || index >= capture->argc || !arg || length < 0 ||
        (uint64_t)length >= SIZE_MAX || memchr(arg, '\0', (size_t)length)) return KEEL_OS_INVALID;
    char* copy = malloc((size_t)length + 1);
    if (!copy) return KEEL_OS_ERROR;
    memcpy(copy, arg, (size_t)length);
    copy[length] = '\0';
    free(capture->argv[index]);
    capture->argv[index] = copy;
    return 0;
}

int32_t keel_process_capture_run(int64_t handle, int64_t max_bytes, int64_t timeout_ns) {
    process_capture_t* capture = capture_from_handle(handle);
    if (!capture || max_bytes < 0 || (uint64_t)max_bytes > SIZE_MAX || timeout_ns < 0)
        return KEEL_OS_INVALID;
    for (int64_t i = 0; i < capture->argc; ++i) {
        if (!capture->argv[i]) return KEEL_OS_INVALID;
    }
    keel_process_output_destroy(&capture->output);
    return keel_process_run((const char* const*)capture->argv, (size_t)max_bytes, (uint64_t)timeout_ns,
                            keel_cancel_current(), &capture->output);
}

static keel_process_bytes_t* capture_stream(int64_t handle, int32_t stream) {
    process_capture_t* capture = capture_from_handle(handle);
    return stream == 0 ? &capture->output.stdout_bytes : &capture->output.stderr_bytes;
}

int64_t keel_process_capture_length(int64_t handle, int32_t stream) {
    return (int64_t)capture_stream(handle, stream)->len;
}

int64_t keel_process_capture_copy(int64_t handle, int32_t stream, int64_t buffer) {
    keel_process_bytes_t* bytes = capture_stream(handle, stream);
    if ((uint64_t)keel_bytes_capacity(buffer) < bytes->len) return KEEL_OS_INVALID;
    if (bytes->len) memcpy(keel_bytes_data(buffer), bytes->data, bytes->len);
    keel_bytes_commit(buffer, (int64_t)bytes->len);
    return (int64_t)bytes->len;
}

int64_t keel_process_capture_exit_code(int64_t handle) { return capture_from_handle(handle)->output.exit_code; }
int32_t keel_process_capture_signal(int64_t handle) { return capture_from_handle(handle)->output.signal_num; }
int32_t keel_process_capture_timed_out(int64_t handle) { return capture_from_handle(handle)->output.timed_out; }

void keel_process_capture_destroy(int64_t handle) {
    process_capture_t* capture = capture_from_handle(handle);
    if (!capture) return;
    for (int64_t i = 0; i < capture->argc; ++i) free(capture->argv[i]);
    free(capture->argv);
    keel_process_output_destroy(&capture->output);
    free(capture);
}

static uint8_t* crypto_buffer(int64_t handle) { return (uint8_t*)keel_bytes_data(handle); }
static size_t crypto_size(int64_t handle) { return (size_t)keel_bytes_len(handle); }

static int32_t crypto_commit(int64_t out, int32_t status, size_t size) {
    if (status == 0) keel_bytes_commit(out, (int64_t)size);
    return status;
}

static void crypto_wipe(uint8_t* bytes, size_t len) {
    volatile uint8_t* p = bytes;
    while (len > 0) {
        *p++ = 0;
        --len;
    }
}

#if defined(_WIN32)
typedef LONG (WINAPI *bcrypt_random_fn)(void*, unsigned char*, unsigned long, unsigned long);
static INIT_ONCE random_once = INIT_ONCE_STATIC_INIT;
static bcrypt_random_fn bcrypt_random;

static BOOL CALLBACK init_bcrypt(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    HMODULE module = LoadLibraryExW(L"bcrypt.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!module) return TRUE;
    FARPROC symbol = GetProcAddress(module, "BCryptGenRandom");
    if (symbol) memcpy(&bcrypt_random, &symbol, sizeof(symbol));
    else FreeLibrary(module);
    return TRUE;
}
#endif

int32_t keel_crypto_random_bytes(uint8_t* out, size_t len) {
    if (!out && len) return KEEL_CRYPTO_INVALID;
    const char* failure = getenv("KEEL_CSPRNG_FAIL_TEST");
    if (failure && strcmp(failure, "1") == 0) goto fail;
    if (!len) return 0;
#if defined(__APPLE__)
    arc4random_buf(out, len);
#elif defined(__linux__)
    for (size_t at = 0; at < len;) {
        size_t chunk = len - at < (1U << 20) ? len - at : (1U << 20);
        ssize_t read = getrandom(out + at, chunk, 0);
        if (read < 0 && errno == EINTR) continue;
        if (read <= 0) goto fail;
        at += (size_t)read;
    }
#elif defined(_WIN32)
    InitOnceExecuteOnce(&random_once, init_bcrypt, NULL, NULL);
    for (size_t at = 0; at < len;) {
        unsigned long chunk = len - at > ULONG_MAX ? ULONG_MAX : (unsigned long)(len - at);
        const unsigned long use_system_preferred_rng = 2;
        if (!bcrypt_random || bcrypt_random(NULL, out + at, chunk, use_system_preferred_rng) != 0)
            goto fail;
        at += chunk;
    }
#else
    goto fail;
#endif
    return 0;

fail:
    crypto_wipe(out, len);
    return KEEL_CRYPTO_SYSTEM;
}

void keel_crypto_wipe_buffer(int64_t out) {
    if (!out) return;
    crypto_wipe(crypto_buffer(out), crypto_size(out));
    keel_bytes_commit(out, 0);
}

int32_t keel_crypto_random_buffer(int64_t out) {
    if (!out) return KEEL_CRYPTO_INVALID;
    keel_crypto_wipe_buffer(out);
    size_t count = (size_t)keel_bytes_capacity(out);
    return crypto_commit(out, keel_crypto_random_bytes(crypto_buffer(out), count), count);
}
