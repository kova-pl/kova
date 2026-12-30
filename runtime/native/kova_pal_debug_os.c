#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "kova/runtime/rt_os_crypto.h"
#include "kova/runtime/rt_debug.h"
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_conc.h"
#include "rt_atomic.h"
#include "kova_pal_debug_os.h"

#include <inttypes.h>
#include <fcntl.h>
#if !defined(_WIN32)
#include <dlfcn.h>
#endif
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <direct.h>
#include <wchar.h>
#include <ws2tcpip.h>
#include <afunix.h>
#ifndef SIO_AF_UNIX_GETPEERPID
#define SIO_AF_UNIX_GETPEERPID _WSAIOR(IOC_VENDOR, 256)
#endif
#include <psapi.h>
#include "kova_pal_windows_env.h"
typedef SOCKET signal_fd_t;
#define SIGNAL_INVALID INVALID_SOCKET
#else
#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <spawn.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <mach/mach.h>
#include <mach-o/getsect.h>
#elif defined(__linux__)
#include <sys/random.h>
#endif
typedef int signal_fd_t;
#define SIGNAL_INVALID (-1)
#endif

#if defined(_WIN32)
bool kova_pal_signal_endpoints(signal_fd_t ends[2]) {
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

bool kova_pal_signal_endpoints(int ends[2]) { return make_pipe(ends, true); }
#endif

typedef struct {
#if defined(_WIN32)
    HANDLE child;
    HANDLE job;
    HANDLE readers[2];
#else
    pid_t child;
    int readers[2];
    bool reaped;
    bool stream_eof[2];
#endif
    bool exited;
} process_t;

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

static bool win_prepare_inherited_stdio(HANDLE raw, DWORD access, HANDLE* prepared) {
    SECURITY_ATTRIBUTES inherit = { sizeof(inherit), NULL, TRUE };
    if (raw && raw != INVALID_HANDLE_VALUE &&
        DuplicateHandle(GetCurrentProcess(), raw, GetCurrentProcess(), prepared, 0, TRUE,
                        DUPLICATE_SAME_ACCESS)) {
        return true;
    }
    *prepared = CreateFileW(L"NUL", access, FILE_SHARE_READ | FILE_SHARE_WRITE,
                            &inherit,
                            OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    return *prepared != INVALID_HANDLE_VALUE;
}

static wchar_t* child_environment(const char* const overrides[]) {
    wchar_t* inherited = GetEnvironmentStringsW();
    if (!inherited) return NULL;
    wchar_t* block = build_windows_environment(inherited, overrides, process_widen);
    FreeEnvironmentStringsW(inherited);
    return block;
}

static HANDLE kova_win_create_kill_job(void) {
    HANDLE job = CreateJobObjectW(NULL, NULL);
    if (!job) return NULL;
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limit_info;
    memset(&limit_info, 0, sizeof(limit_info));
    limit_info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, &limit_info, sizeof(limit_info))) {
        CloseHandle(job);
        return NULL;
    }
    return job;
}

static void kova_win_terminate_process_tree(HANDLE job, HANDLE process) {
    if (job && TerminateJobObject(job, 1)) {
        return;
    }
    if (process) {
        TerminateProcess(process, 1);
    }
}

static bool process_start(process_t* process, const char* const argv[], const char* directory, const char* const overrides[]) {
    STARTUPINFOEXW startup = {0};
    startup.StartupInfo.cb = sizeof(startup);
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    PROCESS_INFORMATION info;
    SECURITY_ATTRIBUTES inherit = { sizeof(inherit), NULL, TRUE };
    HANDLE child_io[3] = { INVALID_HANDLE_VALUE, NULL, NULL };
    HANDLE job = NULL;
    SIZE_T attr_size = 0;
    bool attr_ready = false;
    bool started = false;
    wchar_t* line = malloc(32767 * sizeof(*line));
    wchar_t* program = process_widen(argv[0]);
    wchar_t* environment = overrides ? child_environment(overrides) : NULL;
    wchar_t* cwd = directory ? process_widen(directory) : NULL;
    wchar_t* executable = malloc(32768 * sizeof(*executable));
    if (overrides && !environment) goto done;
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
    job = kova_win_create_kill_job();
    DWORD creation_flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT;
    if (job) creation_flags |= CREATE_SUSPENDED;
    started = CreateProcessW(executable, line, NULL, NULL, TRUE, creation_flags,
                             environment, cwd, &startup.StartupInfo, &info) != 0;
    if (started) {
        if (job) {
            if (!AssignProcessToJobObject(job, info.hProcess)) {
                CloseHandle(job);
                job = NULL;
            }
            if (ResumeThread(info.hThread) == (DWORD)-1) {
                kova_win_terminate_process_tree(job, info.hProcess);
                WaitForSingleObject(info.hProcess, INFINITE);
                CloseHandle(info.hThread);
                CloseHandle(info.hProcess);
                started = false;
                goto done;
            }
        }
        process->child = info.hProcess;
        process->job = job;
        job = NULL;
        CloseHandle(info.hThread);
    }
done:
    if (job) CloseHandle(job);
    if (attr_ready) DeleteProcThreadAttributeList(startup.lpAttributeList);
    free(startup.lpAttributeList);
    if (child_io[0] != INVALID_HANDLE_VALUE) CloseHandle(child_io[0]);
    for (int i = 1; i < 3; ++i) {
        if (child_io[i]) CloseHandle(child_io[i]);
    }
    if (!started) {
        for (int i = 0; i < 2; ++i) {
            if (process->readers[i] != INVALID_READER) {
                CloseHandle(process->readers[i]);
                process->readers[i] = INVALID_READER;
            }
        }
    }
    free(executable);
    free(environment);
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

static void process_terminate(process_t* process) {
    if (!process) return;
    kova_win_terminate_process_tree(process->job, process->child);
}

#else
#define INVALID_READER (-1)

#if defined(__APPLE__)
#include <crt_externs.h>
#else
extern char** environ;
#endif

static void kova_posix_kill_process_tree(pid_t pid, int sig) {
    if (pid <= 0) return;
    int rc;
    do {
        rc = kill(-pid, sig);
    } while (rc < 0 && errno == EINTR);
    if (rc < 0 && errno == ESRCH) {
        do {
            rc = kill(pid, sig);
        } while (rc < 0 && errno == EINTR);
    }
}

static bool process_start(process_t* process, const char* const argv[], const char* directory, const char* const overrides[]) {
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
    short flags = POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETPGROUP;
#if defined(__APPLE__)
    flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif
    if (posix_spawnattr_setsigmask(&attrs, &unblocked) != 0 ||
        posix_spawnattr_setsigdefault(&attrs, &defaults) != 0 ||
        posix_spawnattr_setpgroup(&attrs, 0) != 0 ||
        posix_spawnattr_setflags(&attrs, flags) != 0) goto done;
#if defined(__APPLE__)
    char** env = *_NSGetEnviron();
#else
    char** env = environ;
#endif
    char** edited = NULL;
    if (overrides) {
        size_t count = 0, extra = 0;
        while (env && env[count]) ++count;
        while (overrides[extra]) ++extra;
        edited = calloc(count + extra + 1, sizeof(*edited));
        if (!edited) goto done;
        if (count) memcpy(edited, env, count * sizeof(*edited));
        for (size_t i = 0; i < extra; ++i) {
            const char* pair = overrides[i];
            if (!pair[0]) { free(edited); goto done; }
            const char* eq = strchr(pair, '=');
            if (!eq) {
                size_t klen = strlen(pair);
                size_t out = 0;
                for (size_t j = 0; j < count; ++j) {
                    if (strncmp(edited[j], pair, klen) == 0 && edited[j][klen] == '=') continue;
                    edited[out++] = edited[j];
                }
                count = out;
                edited[count] = NULL;
            } else {
                size_t key = (size_t)(eq - pair);
                if (!key) { free(edited); goto done; }
                size_t j = 0;
                while (j < count && strncmp(edited[j], pair, key + 1)) ++j;
                edited[j] = (char*)pair;
                if (j == count) { ++count; edited[count] = NULL; }
            }
        }
        env = edited;
    }
    pid_t child;
    if (posix_spawnp(&child, argv[0], &actions, &attrs, (char* const*)argv, env) == 0) {
        process->child = child;
        started = true;
    }
    free(edited);
done:
    if (attrs_ready) posix_spawnattr_destroy(&attrs);
    if (actions_ready) posix_spawn_file_actions_destroy(&actions);
    for (int i = 0; i < 2; ++i) {
        if (pipes[i][1] >= 0) close(pipes[i][1]);
        if (pipes[i][0] >= 0) {
            if (started) {
                process->readers[i] = pipes[i][0];
            } else {
                close(pipes[i][0]);
            }
        }
    }
    return started;
}

static int read_pipe(int pipe, uint8_t* buffer, size_t len) {
    ssize_t count = read(pipe, buffer, len);
    if (count >= 0) return (int)count;
    return errno == EAGAIN || errno == EINTR ? -2 : -1;
}

static void close_reader(keel_reactor_t* reactor, int reader) { keel_reactor_close_fd(reactor, reader); }

static bool process_status(process_t* process, keel_process_output_t* output) {
    siginfo_t info;
    memset(&info, 0, sizeof(info));
    int rc = waitid(P_PID, (id_t)process->child, &info, WEXITED | WNOHANG | WNOWAIT);
    if (rc < 0) {
        if (errno == EINTR) return true;
        // A host may reap children itself or set SIGCHLD to SIG_IGN.
        if (errno == ECHILD) {
            process->exited = true;
            process->reaped = true;
        }
        return false;
    }
    if (info.si_pid != process->child) return true;
    process->exited = true;
    output->signal_num = (info.si_code == CLD_KILLED || info.si_code == CLD_DUMPED) ? info.si_status : 0;
    output->exit_code = info.si_code == CLD_EXITED ? info.si_status : -1;
    return true;
}

static void process_terminate(process_t* process) {
    if (!process || process->child <= 0 || process->reaped) return;
    kova_posix_kill_process_tree(process->child, SIGKILL);
}
#endif

static int64_t process_reap_blocking(void* arg) {
    process_t* process = arg;
#if defined(_WIN32)
    WaitForSingleObject(process->child, INFINITE);
#else
    if (process->child > 0 && !process->reaped) {
        int status;
        while (waitpid(process->child, &status, 0) < 0 && errno == EINTR) {}
        process->reaped = true;
    }
#endif
    return 0;
}


size_t kova_pal_process_size(void) { return sizeof(process_t); }

bool kova_pal_process_start(process_t* process, const char* const argv[], const char* directory, const char* const overrides[]) {
#if defined(_WIN32)
    process->child = NULL;
    process->job = NULL;
#else
    process->child = 0;
    process->reaped = false;
    process->stream_eof[0] = false;
    process->stream_eof[1] = false;
#endif
    process->exited = false;
    process->readers[0] = process->readers[1] = INVALID_READER;
    return process_start(process, argv, directory, overrides);
}

bool kova_pal_process_alive(const process_t* process) { return process->child && !process->exited; }

bool kova_pal_process_status(process_t* process, keel_process_output_t* output) {
    return !kova_pal_process_alive(process) || process_status(process, output);
}

int32_t kova_pal_process_read(process_t* process, int32_t stream, uint8_t* bytes, size_t length) {
    if (process->readers[stream] == INVALID_READER) return 0;
    int32_t rc = read_pipe(process->readers[stream], bytes, length);
#if !defined(_WIN32)
    if (rc == 0 || rc == -1) process->stream_eof[stream] = true;
#endif
    return rc;
}

void kova_pal_process_close_reader(process_t* process, int32_t stream, keel_reactor_t* reactor) {
    if (process->readers[stream] == INVALID_READER) return;
#if !defined(_WIN32)
    if (!process->stream_eof[stream] && !process->reaped && process->child > 0) {
        kova_posix_kill_process_tree(process->child, SIGKILL);
    }
#endif
    close_reader(reactor, process->readers[stream]);
    process->readers[stream] = INVALID_READER;
}

intptr_t kova_pal_process_wait_fd(const process_t* process, int32_t stream) {
#if defined(_WIN32)
    (void)process;
    (void)stream;
    return -1;
#else
    return process->readers[stream];
#endif
}

void kova_pal_process_kill(process_t* process) { process_terminate(process); }
void kova_pal_process_reap(process_t* process) { keel_ffi_offload_blocking(process_reap_blocking, process); }
void kova_pal_process_release(process_t* process) {
#if defined(_WIN32)
    if (process->job) {
        CloseHandle(process->job);
        process->job = NULL;
    }
    if (process->child) {
        CloseHandle(process->child);
        process->child = NULL;
    }
#else
    if (process->child > 0 && !process->reaped) {
        int status;
        while (waitpid(process->child, &status, 0) < 0 && errno == EINTR) {}
        process->reaped = true;
    }
#endif
}

/* Extended process runner supporting inherited stdio, env_remove, and stdin piping. */
typedef struct {
    int64_t exit_code;
    int32_t signal_num;
    int32_t timed_out;
    uint8_t* streams[2];
    size_t lens[2];
    size_t caps[2];
} kova_rt_proc_result_t;

static void kova_rt_proc_result_free(kova_rt_proc_result_t* res) {
    if (!res) return;
    free(res->streams[0]);
    free(res->streams[1]);
    free(res);
}

static bool kova_rt_proc_append(kova_rt_proc_result_t* res, int stream,
                                const uint8_t* data, size_t count,
                                size_t* remaining) {
    if (count == 0 || *remaining == 0) return true;
    size_t kept = count < *remaining ? count : *remaining;
    if (kept > SIZE_MAX - res->lens[stream]) return false;
    size_t needed = res->lens[stream] + kept;
    if (needed > res->caps[stream]) {
        size_t cap = res->caps[stream];
        if (cap == 0) {
            cap = 1024;
        } else {
            if (cap > SIZE_MAX / 2) return false;
            cap *= 2;
        }
        while (cap < needed) {
            if (cap > SIZE_MAX / 2) return false;
            cap *= 2;
        }
        uint8_t* grown = realloc(res->streams[stream], cap);
        if (!grown) return false;
        res->streams[stream] = grown;
        res->caps[stream] = cap;
    }
    memcpy(res->streams[stream] + res->lens[stream], data, kept);
    res->lens[stream] = needed;
    *remaining -= kept;
    return true;
}

static bool kova_rt_proc_is_canceled(uintptr_t cancel_handle, _Atomic int* cancel_flag,
                                     uint64_t cancel_deadline_ns, uint64_t now_ns,
                                     uint64_t cmd_deadline_ns) {
    if (cancel_flag != NULL &&
        atomic_load_explicit(cancel_flag, memory_order_acquire) != 0) {
        return true;
    }
    if (cancel_handle != 0 &&
        keel_cancel_is_canceled((const keel_cancel_state_t*)cancel_handle)) {
        return true;
    }
    if (cancel_deadline_ns != 0 && now_ns >= cancel_deadline_ns &&
        (cmd_deadline_ns == 0 || cancel_deadline_ns <= cmd_deadline_ns)) {
        return true;
    }
    return false;
}

static uint64_t kova_rt_proc_next_deadline(uint64_t a, uint64_t b) {
    if (a == 0) return b;
    if (b == 0) return a;
    return a < b ? a : b;
}

static bool kova_rt_unpack_strings(const uint8_t* packed, size_t packed_len,
                                   size_t count, const char*** out_vec) {
    *out_vec = NULL;
    if (count == 0) return true;
    if (!packed) return false;
    const char** vec = calloc(count + 1, sizeof(*vec));
    if (!vec) return false;
    size_t offset = 0;
    for (size_t i = 0; i < count; ++i) {
        if (offset >= packed_len) {
            free(vec);
            return false;
        }
        const uint8_t* nul = memchr(packed + offset, 0, packed_len - offset);
        if (!nul) {
            free(vec);
            return false;
        }
        vec[i] = (const char*)(packed + offset);
        offset = (size_t)(nul - packed) + 1;
    }
    *out_vec = vec;
    return true;
}

#if !defined(_WIN32)
static uint64_t kova_rt_proc_now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

static bool kova_rt_make_stdin_pipe(int ends[2]) {
#if defined(__linux__)
    if (pipe2(ends, O_CLOEXEC) != 0) return false;
#else
    if (pipe(ends) != 0) return false;
    for (int i = 0; i < 2; ++i) {
        if (fcntl(ends[i], F_SETFD, FD_CLOEXEC) < 0) goto fail;
    }
#endif
    for (int i = 0; i < 2; ++i) {
        if (ends[i] < 3) {
            int fd = fcntl(ends[i], F_DUPFD_CLOEXEC, 3);
            if (fd < 0) goto fail;
            close(ends[i]);
            ends[i] = fd;
        }
    }
    /* Keep child read end ends[0] blocking; set parent write end ends[1] non-blocking. */
    int flags = fcntl(ends[1], F_GETFL);
    if (flags < 0 || fcntl(ends[1], F_SETFL, flags | O_NONBLOCK) < 0) goto fail;
#if defined(__APPLE__) && defined(F_SETNOSIGPIPE)
    (void)fcntl(ends[1], F_SETNOSIGPIPE, 1);
#endif
    return true;
fail:
    close(ends[0]);
    close(ends[1]);
    ends[0] = ends[1] = -1;
    return false;
}

static ssize_t kova_rt_write_stdin(int fd, const uint8_t* data, size_t len) {
#if defined(__APPLE__) && defined(F_SETNOSIGPIPE)
    return write(fd, data, len);
#else
    sigset_t block, prev, pending;
    sigemptyset(&block);
    sigaddset(&block, SIGPIPE);
    bool masked = pthread_sigmask(SIG_BLOCK, &block, &prev) == 0;
    bool already_pending = false;
    if (masked && sigpending(&pending) == 0) {
        already_pending = sigismember(&pending, SIGPIPE) == 1;
    }
    ssize_t n = write(fd, data, len);
    int saved = errno;
    if (masked) {
        if (!already_pending && sigpending(&pending) == 0 && sigismember(&pending, SIGPIPE) == 1) {
            struct timespec zero = {0, 0};
            (void)sigtimedwait(&block, NULL, &zero);
        }
        (void)pthread_sigmask(SIG_SETMASK, &prev, NULL);
    }
    errno = saved;
    return n;
#endif
}

static char** kova_rt_build_posix_env(const char* const overrides[], bool* ok) {
    *ok = true;
#if defined(__APPLE__)
    char** base = *_NSGetEnviron();
#else
    char** base = environ;
#endif
    if (!overrides || !overrides[0]) return base;
    size_t count = 0, extra = 0;
    while (base && base[count]) ++count;
    while (overrides[extra]) ++extra;
    char** edited = calloc(count + extra + 1, sizeof(*edited));
    if (!edited) {
        *ok = false;
        return NULL;
    }
    if (count) memcpy(edited, base, count * sizeof(*edited));
    for (size_t i = 0; i < extra; ++i) {
        const char* entry = overrides[i];
        if (!entry[0]) {
            free(edited);
            *ok = false;
            return NULL;
        }
        const char* eq = strchr(entry, '=');
        if (!eq) {
            size_t klen = strlen(entry);
            size_t out = 0;
            for (size_t j = 0; j < count; ++j) {
                if (strncmp(edited[j], entry, klen) == 0 && edited[j][klen] == '=') continue;
                edited[out++] = edited[j];
            }
            count = out;
            edited[count] = NULL;
        } else {
            size_t key = (size_t)(eq - entry);
            if (!key) {
                free(edited);
                *ok = false;
                return NULL;
            }
            size_t j = 0;
            while (j < count && strncmp(edited[j], entry, key + 1)) ++j;
            edited[j] = (char*)entry;
            if (j == count) {
                ++count;
                edited[count] = NULL;
            }
        }
    }
    return edited;
}
typedef struct {
    pid_t pid;
    bool started;
    bool exited;
    bool reaped;
    bool group_killed;
} kova_rt_posix_child_t;

static bool kova_rt_posix_child_owned(const kova_rt_posix_child_t* child) {
    return child && child->started && !child->reaped && child->pid > 0;
}

static void kova_rt_posix_child_kill_if_owned(kova_rt_posix_child_t* child) {
    if (!kova_rt_posix_child_owned(child) || child->group_killed) return;
    child->group_killed = true;
    kova_posix_kill_process_tree(child->pid, SIGKILL);
}

static bool kova_rt_posix_check_limits(
    kova_rt_proc_result_t* res,
    kova_rt_posix_child_t* child_state,
    uintptr_t cancel_handle,
    _Atomic int* cancel_flag,
    uint64_t cancel_deadline_ns,
    uint64_t deadline,
    int32_t* status_code) {
    uint64_t now = (deadline || cancel_deadline_ns) ? kova_rt_proc_now_ns() : 0;
    if (kova_rt_proc_is_canceled(cancel_handle, cancel_flag, cancel_deadline_ns, now,
                                 res->timed_out ? 0 : deadline)) {
        *status_code = -4;
        return false;
    }
    if (deadline && now >= deadline && !res->timed_out) {
        res->timed_out = 1;
        kova_rt_posix_child_kill_if_owned(child_state);
    }
    return true;
}
#else
typedef struct {
    HANDLE pipe;
    const uint8_t* data;
    size_t len;
    volatile LONG stop;
} kova_rt_win_stdin_ctx_t;

static DWORD WINAPI kova_rt_win_stdin_writer_proc(LPVOID param) {
    kova_rt_win_stdin_ctx_t* ctx = (kova_rt_win_stdin_ctx_t*)param;
    size_t written_total = 0;
    while (written_total < ctx->len && InterlockedCompareExchange(&ctx->stop, 0, 0) == 0) {
        size_t rem = ctx->len - written_total;
        DWORD chunk = rem > 4096 ? 4096 : (DWORD)rem;
        DWORD wrote = 0;
        if (!WriteFile(ctx->pipe, ctx->data + written_total, chunk, &wrote, NULL) || wrote == 0) {
            break;
        }
        written_total += (size_t)wrote;
    }
    if (ctx->pipe != NULL) {
        CloseHandle(ctx->pipe);
        ctx->pipe = NULL;
    }
    return 0;
}

static void kova_rt_win_stdin_stop_and_join(HANDLE* writer_thread, kova_rt_win_stdin_ctx_t* ctx) {
    if (!writer_thread || !*writer_thread) return;
    InterlockedExchange(&ctx->stop, 1);
    while (WaitForSingleObject(*writer_thread, 0) != WAIT_OBJECT_0) {
        CancelSynchronousIo(*writer_thread);
        if (WaitForSingleObject(*writer_thread, 10) == WAIT_OBJECT_0) {
            break;
        }
    }
    CloseHandle(*writer_thread);
    *writer_thread = NULL;
}
#endif

static int32_t kova_rt_process_run_ext_impl(
    const uint8_t* argv_packed, size_t argv_bytes, size_t argc,
    const char* directory,
    const uint8_t* env_packed, size_t env_bytes, size_t envc,
    uint32_t stdio_flags,
    const uint8_t* stdin_data, size_t stdin_len,
    int64_t max_bytes, int64_t timeout_ns,
    uintptr_t cancel_handle, _Atomic int* cancel_flag, uint64_t cancel_deadline_ns,
    int64_t* out_handle) {
    if (!out_handle) return -2;
    *out_handle = 0;
    if (argc == 0 || max_bytes < 0 || timeout_ns < 0) return -2;
    if (stdin_len > 0 && !stdin_data) return -2;

    const char** argv = NULL;
    const char** env_ops = NULL;
    if (!kova_rt_unpack_strings(argv_packed, argv_bytes, argc, &argv)) return -2;
    if (!argv || !argv[0] || argv[0][0] == '\0') {
        free(argv);
        return -2;
    }
    if (envc > 0 && !kova_rt_unpack_strings(env_packed, env_bytes, envc, &env_ops)) {
        free(argv);
        return -2;
    }
    if (env_ops) {
        for (size_t i = 0; i < envc; ++i) {
            if (!env_ops[i][0] || env_ops[i][0] == '=') {
                free(env_ops);
                free(argv);
                return -2;
            }
        }
    }

    kova_rt_proc_result_t* res = calloc(1, sizeof(*res));
    if (!res) {
        free(env_ops);
        free(argv);
        return -1;
    }

    const bool stdin_pipe = (stdio_flags & 8u) != 0;
    const bool stdin_inherit = !stdin_pipe && ((stdio_flags & 1u) != 0);
    const bool stdout_inherit = (stdio_flags & 2u) != 0;
    const bool stderr_inherit = (stdio_flags & 4u) != 0;
    size_t remaining = (size_t)max_bytes;
    int32_t status_code = -1;

#if defined(_WIN32)
    STARTUPINFOEXW startup = {0};
    startup.StartupInfo.cb = sizeof(startup);
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    PROCESS_INFORMATION info;
    SECURITY_ATTRIBUTES inherit = { sizeof(inherit), NULL, TRUE };
    HANDLE child_io[3] = { INVALID_HANDLE_VALUE, INVALID_HANDLE_VALUE, INVALID_HANDLE_VALUE };
    bool own_child_io[3] = { false, false, false };
    HANDLE stdin_writer = NULL;
    HANDLE readers[2] = { NULL, NULL };
    HANDLE job = NULL;
    SIZE_T attr_size = 0;
    bool attr_ready = false;
    bool started = false;
    bool exited = false;
    HANDLE writer_thread = NULL;
    kova_rt_win_stdin_ctx_t stdin_ctx = { NULL, NULL, 0, 0 };
    wchar_t* line = malloc(32767 * sizeof(*line));
    wchar_t* program = process_widen(argv[0]);
    wchar_t* environment = env_ops ? child_environment(env_ops) : NULL;
    wchar_t* cwd = (directory && directory[0]) ? process_widen(directory) : NULL;
    wchar_t* executable = malloc(32768 * sizeof(*executable));
    if (kova_rt_proc_is_canceled(cancel_handle, cancel_flag, cancel_deadline_ns,
                                 cancel_deadline_ns ? keel_monotonic_now_ns() : 0, 0)) {
        status_code = -4;
        goto win_done;
    }
    if (env_ops && !environment) goto win_done;
    if (!line || !program || !executable || ((directory && directory[0]) && !cwd) || wcschr(program, L'"')) goto win_done;
    wchar_t* filename = NULL;
    DWORD resolved = SearchPathW(NULL, program, L".exe", 32768, executable, &filename);
    if (resolved == 0 || resolved >= 32768 || !filename) goto win_done;
    size_t used = 0;
    for (size_t i = 0; argv[i]; ++i) {
        wchar_t* arg = process_widen(argv[i]);
        bool ok = arg && append_windows_arg(line, &used, arg);
        free(arg);
        if (!ok) goto win_done;
    }
    if (stdin_pipe) {
        if (!CreatePipe(&child_io[0], &stdin_writer, &inherit, 0) ||
            !SetHandleInformation(stdin_writer, HANDLE_FLAG_INHERIT, 0)) goto win_done;
        own_child_io[0] = true;
    } else if (stdin_inherit) {
        if (!win_prepare_inherited_stdio(GetStdHandle(STD_INPUT_HANDLE), GENERIC_READ, &child_io[0])) goto win_done;
        own_child_io[0] = true;
    } else {
        child_io[0] = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                  &inherit, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
        if (child_io[0] == INVALID_HANDLE_VALUE) goto win_done;
        own_child_io[0] = true;
    }
    for (int i = 0; i < 2; ++i) {
        bool inh = (i == 0) ? stdout_inherit : stderr_inherit;
        if (inh) {
            DWORD access = GENERIC_WRITE;
            if (!win_prepare_inherited_stdio(GetStdHandle(i == 0 ? STD_OUTPUT_HANDLE : STD_ERROR_HANDLE),
                                             access, &child_io[i + 1])) goto win_done;
            own_child_io[i + 1] = true;
        } else {
            if (!CreatePipe(&readers[i], &child_io[i + 1], &inherit, 0) ||
                !SetHandleInformation(readers[i], HANDLE_FLAG_INHERIT, 0)) goto win_done;
            own_child_io[i + 1] = true;
        }
    }
    HANDLE handle_list[3];
    size_t handle_count = 0;
    for (int i = 0; i < 3; ++i) {
        if (child_io[i] && child_io[i] != INVALID_HANDLE_VALUE) {
            bool duplicate = false;
            for (size_t j = 0; j < handle_count; ++j) {
                if (handle_list[j] == child_io[i]) {
                    duplicate = true;
                    break;
                }
            }
            if (!duplicate) handle_list[handle_count++] = child_io[i];
        }
    }
    InitializeProcThreadAttributeList(NULL, 1, 0, &attr_size);
    startup.lpAttributeList = malloc(attr_size);
    if (!startup.lpAttributeList ||
        !InitializeProcThreadAttributeList(startup.lpAttributeList, 1, 0, &attr_size)) goto win_done;
    attr_ready = true;
    if (handle_count > 0 &&
        !UpdateProcThreadAttribute(startup.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                   handle_list, handle_count * sizeof(HANDLE), NULL, NULL)) goto win_done;
    startup.StartupInfo.hStdInput = child_io[0];
    startup.StartupInfo.hStdOutput = child_io[1];
    startup.StartupInfo.hStdError = child_io[2];
    job = kova_win_create_kill_job();
    DWORD creation_flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT;
    if (job) creation_flags |= CREATE_SUSPENDED;
    started = CreateProcessW(executable, line, NULL, NULL, TRUE,
                             creation_flags,
                             environment, cwd, &startup.StartupInfo, &info) != 0;
    if (!started) goto win_done;
    if (job) {
        if (!AssignProcessToJobObject(job, info.hProcess)) {
            CloseHandle(job);
            job = NULL;
        }
        if (ResumeThread(info.hThread) == (DWORD)-1) {
            kova_win_terminate_process_tree(job, info.hProcess);
            WaitForSingleObject(info.hProcess, INFINITE);
            CloseHandle(info.hThread);
            CloseHandle(info.hProcess);
            goto win_done;
        }
    }
    uint64_t win_cmd_deadline_ns = 0;
    if (timeout_ns > 0) {
        uint64_t mono_start = keel_monotonic_now_ns();
        win_cmd_deadline_ns = mono_start + (uint64_t)timeout_ns;
        if (win_cmd_deadline_ns < mono_start) win_cmd_deadline_ns = UINT64_MAX;
    }
    CloseHandle(info.hThread);
    for (int i = 0; i < 3; ++i) {
        if (own_child_io[i] && child_io[i] != INVALID_HANDLE_VALUE) {
            CloseHandle(child_io[i]);
            child_io[i] = INVALID_HANDLE_VALUE;
        }
    }
    if (stdin_writer) {
        if (stdin_len == 0) {
            CloseHandle(stdin_writer);
            stdin_writer = NULL;
        } else {
            stdin_ctx.pipe = stdin_writer;
            stdin_ctx.data = stdin_data;
            stdin_ctx.len = stdin_len;
            stdin_ctx.stop = 0;
            writer_thread = CreateThread(NULL, 0, kova_rt_win_stdin_writer_proc, &stdin_ctx, 0, NULL);
            if (!writer_thread) goto win_abort;
            stdin_writer = NULL;
        }
    }
    uint8_t buf[8192];
    for (;;) {
        uint64_t win_now = (win_cmd_deadline_ns || cancel_deadline_ns) ? keel_monotonic_now_ns() : 0;
        if (kova_rt_proc_is_canceled(cancel_handle, cancel_flag, cancel_deadline_ns, win_now,
                                     res->timed_out ? 0 : win_cmd_deadline_ns)) {
            status_code = -4;
            goto win_abort;
        }
        if (win_cmd_deadline_ns && !res->timed_out && win_now >= win_cmd_deadline_ns) {
            res->timed_out = 1;
            if (writer_thread) {
                InterlockedExchange(&stdin_ctx.stop, 1);
                CancelSynchronousIo(writer_thread);
            }
            if (!exited) {
                kova_win_terminate_process_tree(job, info.hProcess);
            } else if (job) {
                TerminateJobObject(job, 1);
            }
        }
        if (!exited) {
            DWORD wait_rc = WaitForSingleObject(info.hProcess, 0);
            if (wait_rc == WAIT_OBJECT_0) {
                DWORD code = 0;
                if (GetExitCodeProcess(info.hProcess, &code)) res->exit_code = (int64_t)code;
                exited = true;
            }
        }
        if (exited && writer_thread && WaitForSingleObject(writer_thread, 0) == WAIT_OBJECT_0) {
            CloseHandle(writer_thread);
            writer_thread = NULL;
        }
        bool progress = false;
        int open_readers = 0;
        for (int i = 0; i < 2; ++i) {
            if (!readers[i]) continue;
            int n = read_pipe(readers[i], buf, sizeof(buf));
            if (n > 0) {
                progress = true;
                open_readers++;
                if (!kova_rt_proc_append(res, i, buf, (size_t)n, &remaining)) goto win_abort;
            } else if (n == -2) {
                open_readers++;
            } else {
                CloseHandle(readers[i]);
                readers[i] = NULL;
            }
        }
        if (exited && (open_readers == 0 || res->timed_out)) {
            status_code = 0;
            break;
        }
        if (!progress) Sleep(2);
    }
win_abort:
    if (!exited) {
        kova_win_terminate_process_tree(job, info.hProcess);
        WaitForSingleObject(info.hProcess, INFINITE);
        exited = true;
    } else if (status_code != 0 && job) {
        TerminateJobObject(job, 1);
    }
    kova_rt_win_stdin_stop_and_join(&writer_thread, &stdin_ctx);
    if (job) {
        CloseHandle(job);
        job = NULL;
    }
    CloseHandle(info.hProcess);
win_done:
    if (job) CloseHandle(job);
    if (attr_ready) DeleteProcThreadAttributeList(startup.lpAttributeList);
    free(startup.lpAttributeList);
    if (stdin_writer) CloseHandle(stdin_writer);
    for (int i = 0; i < 2; ++i) {
        if (readers[i]) CloseHandle(readers[i]);
    }
    for (int i = 0; i < 3; ++i) {
        if (own_child_io[i] && child_io[i] != INVALID_HANDLE_VALUE) CloseHandle(child_io[i]);
    }
    free(executable);
    free(environment);
    free(cwd);
    free(program);
    free(line);
#else
    int in_pipe[2] = {-1, -1};
    int out_pipes[2][2] = {{-1, -1}, {-1, -1}};
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attrs;
    bool actions_ready = false;
    bool attrs_ready = false;
    char** edited_env = NULL;
    bool env_ok = true;
    kova_rt_posix_child_t child_state = { -1, false, false, false, false };

    if (kova_rt_proc_is_canceled(cancel_handle, cancel_flag, cancel_deadline_ns,
                                 cancel_deadline_ns ? kova_rt_proc_now_ns() : 0, 0)) {
        status_code = -4;
        goto posix_done;
    }
    if (stdin_pipe && !kova_rt_make_stdin_pipe(in_pipe)) goto posix_done;
    if (!stdout_inherit && !make_pipe(out_pipes[0], false)) goto posix_done;
    if (!stderr_inherit && !make_pipe(out_pipes[1], false)) goto posix_done;

    if (posix_spawn_file_actions_init(&actions) != 0) goto posix_done;
    actions_ready = true;

    if (directory && directory[0]) {
#if defined(__APPLE__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
#endif
        if (posix_spawn_file_actions_addchdir_np(&actions, directory) != 0) goto posix_done;
#if defined(__APPLE__)
#pragma clang diagnostic pop
#endif
    }

    if (stdin_pipe) {
        if (posix_spawn_file_actions_adddup2(&actions, in_pipe[0], STDIN_FILENO) != 0) goto posix_done;
    } else if (stdin_inherit) {
#if defined(__APPLE__)
        if (posix_spawn_file_actions_addinherit_np(&actions, STDIN_FILENO) != 0) goto posix_done;
#endif
    } else {
        if (posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0) != 0) goto posix_done;
    }

    if (stdout_inherit) {
#if defined(__APPLE__)
        if (posix_spawn_file_actions_addinherit_np(&actions, STDOUT_FILENO) != 0) goto posix_done;
#endif
    } else {
        if (posix_spawn_file_actions_adddup2(&actions, out_pipes[0][1], STDOUT_FILENO) != 0) goto posix_done;
    }

    if (stderr_inherit) {
#if defined(__APPLE__)
        if (posix_spawn_file_actions_addinherit_np(&actions, STDERR_FILENO) != 0) goto posix_done;
#endif
    } else {
        if (posix_spawn_file_actions_adddup2(&actions, out_pipes[1][1], STDERR_FILENO) != 0) goto posix_done;
    }

    if (posix_spawnattr_init(&attrs) != 0) goto posix_done;
    attrs_ready = true;
    sigset_t unblocked, defaults;
    sigemptyset(&unblocked);
    sigemptyset(&defaults);
    sigaddset(&defaults, SIGINT);
    sigaddset(&defaults, SIGTERM);
    sigaddset(&defaults, SIGPIPE);
    short flags = POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETPGROUP;
#if defined(__APPLE__)
    flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif
    if (posix_spawnattr_setsigmask(&attrs, &unblocked) != 0 ||
        posix_spawnattr_setsigdefault(&attrs, &defaults) != 0 ||
        posix_spawnattr_setpgroup(&attrs, 0) != 0 ||
        posix_spawnattr_setflags(&attrs, flags) != 0) goto posix_done;

    char** env = kova_rt_build_posix_env(env_ops, &env_ok);
    if (!env_ok) goto posix_done;
    if (env_ops && env_ops[0]) edited_env = env;

    if (posix_spawnp(&child_state.pid, argv[0], &actions, &attrs, (char* const*)argv, env) != 0) {
        goto posix_done;
    }
    child_state.started = true;

    /* Close child pipe ends in parent immediately. */
    if (in_pipe[0] >= 0) { close(in_pipe[0]); in_pipe[0] = -1; }
    for (int i = 0; i < 2; ++i) {
        if (out_pipes[i][1] >= 0) { close(out_pipes[i][1]); out_pipes[i][1] = -1; }
    }
    if (in_pipe[1] >= 0 && stdin_len == 0) {
        close(in_pipe[1]);
        in_pipe[1] = -1;
    }

    uint64_t deadline = 0;
    if (timeout_ns > 0) {
        uint64_t now = kova_rt_proc_now_ns();
        deadline = now + (uint64_t)timeout_ns;
        if (deadline < now) deadline = UINT64_MAX;
    }

    size_t stdin_written = 0;
    uint8_t buf[8192];

    for (;;) {
        if (!kova_rt_posix_check_limits(res, &child_state, cancel_handle, cancel_flag, cancel_deadline_ns,
                                        deadline, &status_code)) {
            goto posix_done;
        }

        if (!child_state.exited && kova_rt_posix_child_owned(&child_state)) {
            siginfo_t info;
            memset(&info, 0, sizeof(info));
            int wrc = waitid(P_PID, (id_t)child_state.pid, &info, WEXITED | WNOHANG | WNOWAIT);
            if (wrc == 0 && info.si_pid == child_state.pid) {
                child_state.exited = true;
            } else if (wrc < 0 && errno != EINTR) {
                if (errno == ECHILD) {
                    child_state.exited = true;
                    child_state.reaped = true;
                }
                goto posix_done;
            }
        }

        if (in_pipe[1] >= 0 && (child_state.exited || res->timed_out)) {
            close(in_pipe[1]);
            in_pipe[1] = -1;
        }

        if (child_state.exited && out_pipes[0][0] < 0 && out_pipes[1][0] < 0) {
            status_code = 0;
            break;
        }
        if (res->timed_out && child_state.exited) {
            status_code = 0;
            break;
        }

        struct pollfd pfds[3];
        int pmap[3]; /* 0 = stdout, 1 = stderr, 2 = stdin */
        nfds_t nfds = 0;
        if (in_pipe[1] >= 0 && !child_state.exited && !res->timed_out) {
            pfds[nfds].fd = in_pipe[1];
            pfds[nfds].events = POLLOUT;
            pfds[nfds].revents = 0;
            pmap[nfds] = 2;
            ++nfds;
        }
        for (int i = 0; i < 2; ++i) {
            if (out_pipes[i][0] >= 0) {
                pfds[nfds].fd = out_pipes[i][0];
                pfds[nfds].events = POLLIN;
                pfds[nfds].revents = 0;
                pmap[nfds] = i;
                ++nfds;
            }
        }

        if (nfds == 0) {
            /* Waiting for child with inherited stdio. */
            if (!kova_rt_posix_check_limits(res, &child_state, cancel_handle, cancel_flag, cancel_deadline_ns,
                                            deadline, &status_code)) {
                goto posix_done;
            }
            uint64_t sleep_ns = UINT64_C(2000000);
            uint64_t next_dl = kova_rt_proc_next_deadline(res->timed_out ? 0 : deadline,
                                                          cancel_deadline_ns);
            if (next_dl) {
                uint64_t cur = kova_rt_proc_now_ns();
                if (cur >= next_dl) {
                    sleep_ns = 0;
                } else if (next_dl - cur < sleep_ns) {
                    sleep_ns = next_dl - cur;
                }
            }
            if (sleep_ns > 0) {
                struct timespec nap = {0, (long)sleep_ns};
                nanosleep(&nap, NULL);
            }
            if (!kova_rt_posix_check_limits(res, &child_state, cancel_handle, cancel_flag, cancel_deadline_ns,
                                            deadline, &status_code)) {
                goto posix_done;
            }
            continue;
        }

        if (!kova_rt_posix_check_limits(res, &child_state, cancel_handle, cancel_flag, cancel_deadline_ns,
                                        deadline, &status_code)) {
            goto posix_done;
        }

        int wait_ms = 20;
        uint64_t next_dl = kova_rt_proc_next_deadline(res->timed_out ? 0 : deadline,
                                                      cancel_deadline_ns);
        if (next_dl) {
            uint64_t cur = kova_rt_proc_now_ns();
            if (cur >= next_dl) {
                wait_ms = 0;
            } else {
                uint64_t rem_ms = (next_dl - cur + 999999) / 1000000;
                if (rem_ms < (uint64_t)wait_ms) wait_ms = (int)rem_ms;
            }
        }

        int prc = poll(pfds, nfds, wait_ms);
        if (!kova_rt_posix_check_limits(res, &child_state, cancel_handle, cancel_flag, cancel_deadline_ns,
                                        deadline, &status_code)) {
            goto posix_done;
        }
        if (prc < 0 && errno != EINTR) goto posix_done;
        if (prc <= 0) continue;

        for (nfds_t k = 0; k < nfds; ++k) {
            if (pfds[k].revents == 0) continue;
            if (!kova_rt_posix_check_limits(res, &child_state, cancel_handle, cancel_flag, cancel_deadline_ns,
                                            deadline, &status_code)) {
                goto posix_done;
            }
            if (pmap[k] == 2) {
                if (res->timed_out || (pfds[k].revents & (POLLERR | POLLHUP | POLLNVAL))) {
                    if (in_pipe[1] >= 0) {
                        close(in_pipe[1]);
                        in_pipe[1] = -1;
                    }
                } else if (pfds[k].revents & POLLOUT) {
                    ssize_t n = kova_rt_write_stdin(in_pipe[1], stdin_data + stdin_written,
                                                    stdin_len - stdin_written);
                    if (n > 0) {
                        stdin_written += (size_t)n;
                        if (stdin_written >= stdin_len) {
                            close(in_pipe[1]);
                            in_pipe[1] = -1;
                        }
                    } else if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
                        close(in_pipe[1]);
                        in_pipe[1] = -1;
                    }
                }
            } else {
                int s = pmap[k];
                ssize_t n = read(out_pipes[s][0], buf, sizeof(buf));
                if (n > 0) {
                    if (!kova_rt_proc_append(res, s, buf, (size_t)n, &remaining)) goto posix_done;
                } else if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                    close(out_pipes[s][0]);
                    out_pipes[s][0] = -1;
                }
            }
            if (!kova_rt_posix_check_limits(res, &child_state, cancel_handle, cancel_flag, cancel_deadline_ns,
                                            deadline, &status_code)) {
                goto posix_done;
            }
        }
    }

posix_done:
    if (attrs_ready) posix_spawnattr_destroy(&attrs);
    if (actions_ready) posix_spawn_file_actions_destroy(&actions);
    free(edited_env);
    if (in_pipe[0] >= 0) close(in_pipe[0]);
    if (in_pipe[1] >= 0) close(in_pipe[1]);
    for (int i = 0; i < 2; ++i) {
        if (out_pipes[i][0] >= 0) close(out_pipes[i][0]);
        if (out_pipes[i][1] >= 0) close(out_pipes[i][1]);
    }
    if (kova_rt_posix_child_owned(&child_state)) {
        if (status_code != 0 || res->timed_out) {
            kova_rt_posix_child_kill_if_owned(&child_state);
        }
        int wstatus = 0;
        pid_t wrc = -1;
        do {
            wrc = waitpid(child_state.pid, &wstatus, 0);
        } while (wrc < 0 && errno == EINTR);
        if (status_code == 0) {
            if (wrc == child_state.pid && (WIFEXITED(wstatus) || WIFSIGNALED(wstatus))) {
                res->signal_num = WIFSIGNALED(wstatus) ? WTERMSIG(wstatus) : 0;
                res->exit_code = WIFEXITED(wstatus) ? WEXITSTATUS(wstatus) : -1;
            } else if (wrc < 0) {
                status_code = -1;
            }
        }
        child_state.exited = true;
        child_state.reaped = true;
    }
#endif

    free(env_ops);
    free(argv);
    if (status_code != 0) {
        kova_rt_proc_result_free(res);
        return status_code;
    }
    *out_handle = (int64_t)(intptr_t)res;
    return 0;
}

int32_t kova_rt_process_run_ext(
    const uint8_t* argv_packed, size_t argv_bytes, size_t argc,
    const char* directory,
    const uint8_t* env_packed, size_t env_bytes, size_t envc,
    uint32_t stdio_flags,
    const uint8_t* stdin_data, size_t stdin_len,
    int64_t max_bytes, int64_t timeout_ns,
    int64_t* out_handle) {
    return kova_rt_process_run_ext_impl(
        argv_packed, argv_bytes, argc,
        directory,
        env_packed, env_bytes, envc,
        stdio_flags,
        stdin_data, stdin_len,
        max_bytes, timeout_ns,
        0, NULL, 0,
        out_handle);
}

extern void* kova_offload_default_pool(void);
extern int32_t kova_offload_arm_async(void* pool, void* callback, void* arg, void* cancel,
                                      bool wait_admission, void* notify_cb, void* notify_ctx,
                                      void** out_job);
extern bool kova_offload_release_async_detached(void* job);
extern int64_t keel_sync_completion_create(void);
extern void keel_sync_completion_complete(int64_t completion);
extern void keel_sync_completion_destroy(int64_t completion);

enum {
    KOVA_PROC_EXT_JOB_CALLER_DONE = 1u << 0,
    KOVA_PROC_EXT_JOB_WORKER_DONE = 1u << 1,
};

typedef struct {
    _Atomic uint32_t state;
    _Atomic int canceled;
    keel_cancel_subscription_t* sub;
    void* offload_job;
    int64_t done_completion;
    int32_t status;
    size_t argv_bytes;
    size_t argc;
    size_t dir_len;
    size_t env_bytes;
    size_t envc;
    uint32_t stdio_flags;
    size_t stdin_len;
    int64_t max_bytes;
    int64_t timeout_ns;
    uint64_t cancel_deadline_ns;
    int64_t out_handle;
    uint8_t data[];
} kova_rt_proc_ext_job_t;

static void kova_rt_proc_ext_job_cancel_cb(void* arg) {
    kova_rt_proc_ext_job_t* job = (kova_rt_proc_ext_job_t*)arg;
    if (!job) return;
    atomic_store_explicit(&job->canceled, 1, memory_order_release);
}

static void kova_rt_proc_ext_notify_cb(void* ctx, int32_t status) {
    (void)status;
    int64_t done = (int64_t)(intptr_t)ctx;
    if (done != 0) {
        keel_sync_completion_complete(done);
    }
}

int64_t kova_rt_process_ext_job_run(uintptr_t job_addr);

int64_t kova_rt_process_ext_job_create(
    const uint8_t* argv_packed, size_t argv_bytes, size_t argc,
    const char* directory,
    const uint8_t* env_packed, size_t env_bytes, size_t envc,
    uint32_t stdio_flags,
    const uint8_t* stdin_data, size_t stdin_len,
    int64_t max_bytes, int64_t timeout_ns,
    uintptr_t cancel_handle, uint64_t cancel_deadline_ns) {
    if (argv_bytes > 0 && !argv_packed) return 0;
    if (env_bytes > 0 && !env_packed) return 0;
    if (stdin_len > 0 && !stdin_data) return 0;
    size_t dir_len = (directory && directory[0]) ? strlen(directory) : 0;

    size_t total = sizeof(kova_rt_proc_ext_job_t);
    if (argv_bytes > SIZE_MAX - total) return 0;
    total += argv_bytes;
    if (dir_len + 1 > SIZE_MAX - total) return 0;
    total += dir_len + 1;
    if (env_bytes > SIZE_MAX - total) return 0;
    total += env_bytes;
    if (stdin_len > SIZE_MAX - total) return 0;
    total += stdin_len;

    kova_rt_proc_ext_job_t* job = (kova_rt_proc_ext_job_t*)malloc(total);
    if (!job) return 0;

    atomic_init(&job->state, 0u);
    atomic_init(&job->canceled, 0);
    job->sub = NULL;
    job->offload_job = NULL;
    job->done_completion = 0;
    job->status = -1;
    job->argv_bytes = argv_bytes;
    job->argc = argc;
    job->dir_len = dir_len;
    job->env_bytes = env_bytes;
    job->envc = envc;
    job->stdio_flags = stdio_flags;
    job->stdin_len = stdin_len;
    job->max_bytes = max_bytes;
    job->timeout_ns = timeout_ns;
    job->cancel_deadline_ns = cancel_deadline_ns;
    job->out_handle = 0;

    size_t off = 0;
    if (argv_bytes > 0) {
        memcpy(job->data + off, argv_packed, argv_bytes);
        off += argv_bytes;
    }
    if (dir_len > 0) {
        memcpy(job->data + off, directory, dir_len);
    }
    job->data[off + dir_len] = '\0';
    off += dir_len + 1;
    if (env_bytes > 0) {
        memcpy(job->data + off, env_packed, env_bytes);
        off += env_bytes;
    }
    if (stdin_len > 0) {
        memcpy(job->data + off, stdin_data, stdin_len);
    }

    if (cancel_handle != 0) {
        job->sub = keel_cancel_subscribe((keel_cancel_state_t*)cancel_handle,
                                         kova_rt_proc_ext_job_cancel_cb, job);
    }

    void* pool = kova_offload_default_pool();
    if (pool) {
        job->done_completion = keel_sync_completion_create();
        if (job->done_completion == 0) {
            if (job->sub) {
                keel_cancel_unsubscribe(job->sub);
                job->sub = NULL;
            }
            free(job);
            return 0;
        }
        void* offload_job = NULL;
        (void)kova_offload_arm_async(
            pool,
            (void*)(uintptr_t)kova_rt_process_ext_job_run,
            job,
            NULL,
            true,
            (void*)(uintptr_t)kova_rt_proc_ext_notify_cb,
            (void*)(intptr_t)job->done_completion,
            &offload_job);
        if (!offload_job) {
            if (job->sub) {
                keel_cancel_unsubscribe(job->sub);
                job->sub = NULL;
            }
            keel_sync_completion_destroy(job->done_completion);
            job->done_completion = 0;
            free(job);
            return 0;
        }
        job->offload_job = offload_job;
    } else {
        (void)kova_rt_process_ext_job_run((uintptr_t)job);
    }
    return (int64_t)(intptr_t)job;
}

int64_t kova_rt_process_ext_job_completion(int64_t job_addr) {
    if (!job_addr) return 0;
    return ((const kova_rt_proc_ext_job_t*)(intptr_t)job_addr)->done_completion;
}

void kova_rt_process_ext_job_cancel(int64_t job_addr) {
    if (!job_addr) return;
    kova_rt_proc_ext_job_t* job = (kova_rt_proc_ext_job_t*)(intptr_t)job_addr;
    atomic_store_explicit(&job->canceled, 1, memory_order_release);
}

int64_t kova_rt_process_ext_job_run(uintptr_t job_addr) {
    kova_rt_proc_ext_job_t* job = (kova_rt_proc_ext_job_t*)job_addr;
    if (!job) return -2;

    const uint8_t* argv_packed = job->argv_bytes > 0 ? job->data : NULL;
    size_t off = job->argv_bytes;
    const char* directory = (const char*)(job->data + off);
    off += job->dir_len + 1;
    const uint8_t* env_packed = job->env_bytes > 0 ? (job->data + off) : NULL;
    off += job->env_bytes;
    const uint8_t* stdin_data = job->stdin_len > 0 ? (job->data + off) : NULL;

    int64_t out_handle = 0;
    int32_t status = kova_rt_process_run_ext_impl(
        argv_packed, job->argv_bytes, job->argc,
        directory,
        env_packed, job->env_bytes, job->envc,
        job->stdio_flags,
        stdin_data, job->stdin_len,
        job->max_bytes, job->timeout_ns,
        0, &job->canceled, job->cancel_deadline_ns,
        &out_handle);

    job->status = status;
    job->out_handle = out_handle;
    uint32_t prev = atomic_fetch_or_explicit(&job->state, KOVA_PROC_EXT_JOB_WORKER_DONE,
                                             memory_order_acq_rel);
    if ((prev & KOVA_PROC_EXT_JOB_CALLER_DONE) != 0u) {
        if (job->out_handle != 0) {
            kova_rt_proc_result_free((kova_rt_proc_result_t*)(intptr_t)job->out_handle);
            job->out_handle = 0;
        }
        free(job);
        return -4;
    }
    return (int64_t)status;
}

int32_t kova_rt_process_ext_job_take_and_release(int64_t job_addr, int32_t run_completed,
                                                 int64_t* out_handle) {
    if (out_handle) *out_handle = 0;
    if (!job_addr) return -1;
    kova_rt_proc_ext_job_t* job = (kova_rt_proc_ext_job_t*)(intptr_t)job_addr;
    keel_cancel_subscription_t* sub = job->sub;
    job->sub = NULL;
    if (sub) {
        keel_cancel_unsubscribe(sub);
    }
    bool was_canceled = atomic_exchange_explicit(&job->canceled, 1, memory_order_acq_rel) != 0;

    bool detached = false;
    if (job->offload_job) {
        void* offload_job = job->offload_job;
        job->offload_job = NULL;
        detached = kova_offload_release_async_detached(offload_job);
    }
    if (job->done_completion != 0) {
        int64_t done = job->done_completion;
        job->done_completion = 0;
        keel_sync_completion_destroy(done);
    }

    if (!detached) {
        /* Worker either never started (removed while QUEUED) or already finished (DONE). */
        uint32_t st = atomic_load_explicit(&job->state, memory_order_acquire);
        int32_t status = was_canceled ? -4 : -1;
        if (run_completed && (st & KOVA_PROC_EXT_JOB_WORKER_DONE) != 0u) {
            status = job->status;
            if (out_handle) {
                *out_handle = job->out_handle;
                job->out_handle = 0;
            }
        }
        if (job->out_handle != 0) {
            kova_rt_proc_result_free((kova_rt_proc_result_t*)(intptr_t)job->out_handle);
            job->out_handle = 0;
        }
        free(job);
        return status;
    }

    /* Worker is still running (or just finished concurrently): hand off ownership atomically. */
    uint32_t prev = atomic_fetch_or_explicit(&job->state, KOVA_PROC_EXT_JOB_CALLER_DONE,
                                             memory_order_acq_rel);
    if ((prev & KOVA_PROC_EXT_JOB_WORKER_DONE) != 0u) {
        int32_t status = run_completed ? job->status : -4;
        if (run_completed && out_handle) {
            *out_handle = job->out_handle;
            job->out_handle = 0;
        }
        if (job->out_handle != 0) {
            kova_rt_proc_result_free((kova_rt_proc_result_t*)(intptr_t)job->out_handle);
            job->out_handle = 0;
        }
        free(job);
        return status;
    }
    return -4;
}

int64_t kova_rt_process_result_exit_code(int64_t handle) {
    if (!handle) return -1;
    return ((const kova_rt_proc_result_t*)(intptr_t)handle)->exit_code;
}

int32_t kova_rt_process_result_signal(int64_t handle) {
    if (!handle) return 0;
    return ((const kova_rt_proc_result_t*)(intptr_t)handle)->signal_num;
}

int32_t kova_rt_process_result_timed_out(int64_t handle) {
    if (!handle) return 0;
    return ((const kova_rt_proc_result_t*)(intptr_t)handle)->timed_out;
}

int64_t kova_rt_process_result_len(int64_t handle, int32_t stream) {
    if (!handle || (stream != 0 && stream != 1)) return 0;
    return (int64_t)((const kova_rt_proc_result_t*)(intptr_t)handle)->lens[stream];
}

int64_t kova_rt_process_result_copy(int64_t handle, int32_t stream, int64_t bytes_handle) {
    if (!handle || (stream != 0 && stream != 1) || !bytes_handle) return -2;
    const kova_rt_proc_result_t* res = (const kova_rt_proc_result_t*)(intptr_t)handle;
    size_t len = res->lens[stream];
    if ((uint64_t)keel_bytes_capacity(bytes_handle) < (uint64_t)len) return -2;
    if (len > 0) {
        memcpy(keel_bytes_data(bytes_handle), res->streams[stream], len);
    }
    keel_bytes_commit(bytes_handle, (int64_t)len);
    return (int64_t)len;
}

void kova_rt_process_result_destroy(int64_t handle) {
    kova_rt_proc_result_free((kova_rt_proc_result_t*)(intptr_t)handle);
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
bool kova_pal_bcrypt_random(uint8_t* out, size_t len) {
    InitOnceExecuteOnce(&random_once, init_bcrypt, NULL, NULL);
    for (size_t at = 0; at < len;) {
        unsigned long chunk = len - at > ULONG_MAX ? ULONG_MAX : (unsigned long)(len - at);
        const unsigned long use_system_preferred_rng = 2;
        if (!bcrypt_random || bcrypt_random(NULL, out + at, chunk, use_system_preferred_rng) != 0)
            return false;
        at += chunk;
    }
    return true;
}
#endif


#if defined(__APPLE__)
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#elif defined(__linux__)
#include <link.h>
#include <sys/auxv.h>
#include <sys/syscall.h>
#include <sys/uio.h>
extern const unsigned char __ehdr_start[];
#endif

/* Records become immutable after the release publication of their slot. */
static struct {
    atomic_bool ready;
    keel_debug_image_record_t record;
} debug_images[KEEL_CRASH_MAX_IMAGES];
static atomic_uint debug_image_next;

uint32_t kova_pal_debug_image_reserve(void) {
    unsigned next = atomic_load_explicit(&debug_image_next, memory_order_relaxed);
    while (next < KEEL_CRASH_MAX_IMAGES &&
           !atomic_compare_exchange_weak_explicit(&debug_image_next, &next, next + 1,
                                                   memory_order_relaxed, memory_order_relaxed)) {}
    return next;
}

keel_debug_image_record_t* kova_pal_debug_image_slot(uint32_t slot) { return &debug_images[slot].record; }

void kova_pal_debug_image_commit(uint32_t slot) {
    atomic_store_explicit(&debug_images[slot].ready, true, memory_order_release);
}

const keel_debug_image_record_t* kova_pal_debug_image_record(uint32_t slot) {
    return atomic_load_explicit(&debug_images[slot].ready, memory_order_acquire)
        ? &debug_images[slot].record : NULL;
}

/* Leave room for runtime/manual registrations after loader discovery. */
#define KEEL_DEBUG_DISCOVERY_IMAGES (KEEL_CRASH_MAX_IMAGES - 8)

#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT) && (defined(__APPLE__) || defined(__linux__))
static const char* discovery_image_name(const char* path) {
    /* Keep a usable symbol-store name even if a long worktree path does
     * not fit in the frozen record. */
    if (strlen(path) < KEEL_DEBUG_IMAGE_NAME_SIZE) return path;
    const char* basename = strrchr(path, '/');
    return basename && basename[1] ? basename + 1 : path;
}
#endif

#if defined(__APPLE__) || defined(__linux__) || defined(_WIN32)
static void hex_bytes(char* out, size_t size, const uint8_t* bytes, size_t count) {
    static const char digits[] = "0123456789abcdef";
    if (size == 0) return;
    size_t used = 0;
    for (size_t index = 0; index < count && used + 2 < size; ++index) {
        out[used++] = digits[bytes[index] >> 4];
        out[used++] = digits[bytes[index] & 0x0f];
    }
    out[used] = '\0';
}
#endif

#if defined(__APPLE__) || defined(__linux__)
/* Use the same ELF range checks in the Linux loader and the native C tests. */
typedef struct {
    uint64_t offset;
    uint64_t vaddr;
    uint64_t filesz;
    uint64_t memsz;
} elf_file_mapping_t;

static bool elf_file_range_vaddr(const elf_file_mapping_t* load, uint64_t offset,
                                 uint64_t size, uint64_t* vaddr) {
    if (offset < load->offset || load->filesz > load->memsz ||
        load->filesz > UINT64_MAX - load->offset || load->filesz > UINT64_MAX - load->vaddr)
        return false;

    const uint64_t delta = offset - load->offset;
    if (delta > load->filesz || size > load->filesz - delta) return false;
    *vaddr = load->vaddr + delta;
    return true;
}

__attribute__((visibility("hidden")))
const uint8_t* keel_debug_elf_note_data(uintptr_t slide, const elf_file_mapping_t* note,
                                       const elf_file_mapping_t* load, bool readable) {
    uint64_t vaddr;
    if (!readable || !note->filesz || note->filesz > note->memsz ||
        !elf_file_range_vaddr(load, note->offset, note->filesz, &vaddr) || vaddr != note->vaddr ||
        vaddr > UINTPTR_MAX - slide)
        return NULL;

    if (load->memsz > UINT64_MAX - load->vaddr ||
        note->memsz > load->memsz - (vaddr - load->vaddr))
        return NULL;

    const uintptr_t address = slide + (uintptr_t)vaddr;
    if (note->memsz > UINTPTR_MAX - address) return NULL;
    return (const uint8_t*)address;
}

__attribute__((visibility("hidden")))
bool keel_debug_elf_phdr_load_bias(uintptr_t phdr_addr, uint64_t phoff, size_t phnum, size_t phent,
                                  const elf_file_mapping_t* load, uintptr_t* slide) {
    if (!phnum || !phent || phnum > SIZE_MAX / phent) return false;

    uint64_t vaddr;
    if (!elf_file_range_vaddr(load, phoff, phnum * phent, &vaddr) || vaddr > phdr_addr)
        return false;

    *slide = phdr_addr - (uintptr_t)vaddr;
    return true;
}

static bool elf_note_aligned_end(size_t start, uint32_t length, size_t alignment,
                                 size_t remaining, size_t* end) {
    if (length > remaining - start) return false;
    const size_t unaligned_end = start + length;
    const size_t padding = (alignment - unaligned_end % alignment) % alignment;
    if (padding > remaining - unaligned_end) return false;
    *end = unaligned_end + padding;
    return true;
}

__attribute__((visibility("hidden")))
void keel_debug_elf_note_build_id(const uint8_t* note, size_t remaining, uint64_t segment_align,
                                  char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE]) {
    if (segment_align != 0 && segment_align != 1 && segment_align != 4 && segment_align != 8)
        return;
    const size_t alignment = segment_align == 8 ? 8 : 4;
    const uint32_t gnu_build_id = 3; /* NT_GNU_BUILD_ID */

    /* ELF note headers contain three native-endian words in both ELF classes. */
    uint32_t header[3];
    while (remaining >= sizeof(header)) {
        memcpy(header, note, sizeof(header));
        const uint32_t namesz = header[0], descsz = header[1], type = header[2];
        size_t desc, next;
        /* Both offsets are aligned relative to the start of this note. */
        if (!elf_note_aligned_end(sizeof(header), namesz, alignment, remaining, &desc) ||
            !elf_note_aligned_end(desc, descsz, alignment, remaining, &next))
            break;
        if (type == gnu_build_id && namesz == 4 && memcmp(note + sizeof(header), "GNU", 4) == 0 &&
            descsz <= (KEEL_DEBUG_IMAGE_BUILD_ID_SIZE - 1) / 2)
            hex_bytes(build_id, KEEL_DEBUG_IMAGE_BUILD_ID_SIZE, note + desc, descsz);
        note += next;
        remaining -= next;
    }
}

#endif

#if defined(__APPLE__)
static void scan_macho_image(const struct mach_header* header, const char* path, uint32_t flags) {
    if (!header) return;
    const bool is64 = header->magic == MH_MAGIC_64;
    const size_t command_bytes = is64 ? sizeof(struct mach_header_64) : sizeof(struct mach_header);
    const uint8_t* base = (const uint8_t*)header;
    uint64_t text_vmaddr = 0;
    uint64_t high = 0;
    char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE] = {0};
    const uint32_t count = header->ncmds;
    const uint8_t* cursor = base + command_bytes;
    for (uint32_t index = 0; index < count; ++index) {
        const struct load_command* command = (const struct load_command*)cursor;
        if (!command->cmdsize) break;
        if (is64 && command->cmd == LC_SEGMENT_64) {
            const struct segment_command_64* segment = (const struct segment_command_64*)command;
            if (strncmp(segment->segname, "__TEXT", sizeof(segment->segname)) == 0)
                text_vmaddr = segment->vmaddr;
            if (segment->vmaddr + segment->vmsize > high) high = segment->vmaddr + segment->vmsize;
        } else if (!is64 && command->cmd == LC_SEGMENT) {
            const struct segment_command* segment = (const struct segment_command*)command;
            if (strncmp(segment->segname, "__TEXT", sizeof(segment->segname)) == 0)
                text_vmaddr = segment->vmaddr;
            if (segment->vmaddr + segment->vmsize > high) high = segment->vmaddr + segment->vmsize;
        } else if (command->cmd == LC_UUID) {
            const struct uuid_command* uuid = (const struct uuid_command*)command;
            hex_bytes(build_id, sizeof(build_id), uuid->uuid, sizeof(uuid->uuid));
        }
        cursor += command->cmdsize;
    }
    const uintptr_t runtime_base = (uintptr_t)header;
    const uint64_t slide = text_vmaddr < runtime_base ? runtime_base - text_vmaddr : 0;
    const uint64_t size = high > text_vmaddr ? high - text_vmaddr : 0;
    const char* name = path && *path ? path : "<image>";
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    name = discovery_image_name(name);
#endif
    (void)kova_debug_publish_image(name, runtime_base, size, slide, build_id, flags);
}

static void discover_images(void) {
    uint32_t count = _dyld_image_count();
    if (count > KEEL_DEBUG_DISCOVERY_IMAGES) count = KEEL_DEBUG_DISCOVERY_IMAGES;
    for (uint32_t index = 0; index < count; ++index) {
        scan_macho_image(_dyld_get_image_header(index), _dyld_get_image_name(index),
                         index == 0 ? KEEL_DEBUG_IMAGE_MAIN : 0);
    }
}
#elif defined(__linux__)
static elf_file_mapping_t elf_file_mapping(const ElfW(Phdr)* header) {
    return (elf_file_mapping_t){header->p_offset, header->p_vaddr,
                                header->p_filesz, header->p_memsz};
}

static bool publish_elf_image(const ElfW(Phdr)* phdr, size_t phnum, uintptr_t slide,
                              const char* name, bool main) {
    uint64_t low = UINT64_MAX;
    uint64_t high = 0;
    char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE] = {0};
    for (size_t index = 0; index < phnum; ++index) {
        const ElfW(Phdr)* header = &phdr[index];
        if (header->p_type == PT_LOAD) {
            const uint64_t start = slide + header->p_vaddr;
            const uint64_t end = start + header->p_memsz;
            if (start < low) low = start;
            if (end > high) high = end;
        } else if (header->p_type == PT_NOTE) {
            const elf_file_mapping_t note_mapping = elf_file_mapping(header);
            const uint8_t* note = NULL;
            for (size_t load_index = 0; load_index < phnum; ++load_index) {
                const ElfW(Phdr)* segment = &phdr[load_index];
                if (segment->p_type != PT_LOAD) continue;
                const elf_file_mapping_t load = elf_file_mapping(segment);
                note = keel_debug_elf_note_data(slide, &note_mapping, &load,
                                                (segment->p_flags & PF_R) != 0);
                if (note) break;
            }
            if (note) keel_debug_elf_note_build_id(note, header->p_filesz, header->p_align, build_id);
        }
    }
    if (low == UINT64_MAX || high <= low) return false;
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    char path[PATH_MAX];
#else
    char path[KEEL_DEBUG_IMAGE_NAME_SIZE];
#endif
    if (main) {
        const ssize_t length = readlink("/proc/self/exe", path, sizeof(path) - 1);
        if (length > 0) {
            path[length] = '\0';
            name = path;
        } else {
            name = "<main>";
        }
    }
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    name = discovery_image_name(name);
#endif
    return kova_debug_publish_image(name, low, high - low, slide, build_id,
                         main ? KEEL_DEBUG_IMAGE_MAIN : 0) != 0;
}

typedef struct {
    const ElfW(Phdr)* main_phdr;
    uint32_t count;
    bool main_registered;
} elf_discovery_t;

static int discover_phdr(struct dl_phdr_info* info, size_t info_size, void* data) {
    (void)info_size;
    elf_discovery_t* discovery = data;
    const bool main = !info->dlpi_name || !*info->dlpi_name;
    /* musl can report the executable with a nonempty name. Let the auxv
     * fallback register it once with the main-image flag. */
    if (!main && info->dlpi_phdr == discovery->main_phdr) return 0;
    const uint32_t limit = KEEL_DEBUG_DISCOVERY_IMAGES - (!main && !discovery->main_registered);
    if (discovery->count >= limit) return 1;
    if (publish_elf_image(info->dlpi_phdr, info->dlpi_phnum, info->dlpi_addr, info->dlpi_name, main)) {
        ++discovery->count;
        discovery->main_registered |= main;
    }
    return 0;
}

static void discover_images(void) {
    const uintptr_t phdr_addr = getauxval(AT_PHDR);
    const ElfW(Phdr)* phdr = (const ElfW(Phdr)*)phdr_addr;
    elf_discovery_t discovery = { .main_phdr = phdr };
    (void)dl_iterate_phdr(discover_phdr, &discovery);
    if (discovery.main_registered || !phdr || getauxval(AT_PHENT) != sizeof(*phdr)) return;

    const size_t phnum = getauxval(AT_PHNUM);
    if (phnum > (UINTPTR_MAX - phdr_addr) / sizeof(*phdr)) return;
    for (size_t index = 0; index < phnum; ++index) {
        if (phdr[index].p_type != PT_PHDR || phdr[index].p_vaddr > phdr_addr) continue;
        (void)publish_elf_image(phdr, phnum, phdr_addr - phdr[index].p_vaddr, NULL, true);
        return;
    }

    /* Without PT_PHDR, the table and the ELF header can have different
     * file-to-memory translations. Use the load that maps the whole table. */
    const ElfW(Ehdr)* ehdr = (const ElfW(Ehdr)*)__ehdr_start;
    for (size_t index = 0; index < phnum; ++index) {
        if (phdr[index].p_type != PT_LOAD) continue;
        const elf_file_mapping_t load = elf_file_mapping(&phdr[index]);
        uintptr_t slide;
        if (!keel_debug_elf_phdr_load_bias(phdr_addr, ehdr->e_phoff, phnum, sizeof(*phdr),
                                          &load, &slide))
            continue;
        (void)publish_elf_image(phdr, phnum, slide, NULL, true);
        return;
    }
}
#elif defined(_WIN32)
static INIT_ONCE image_discovery_once = INIT_ONCE_STATIC_INIT;

static void pe_extract_build_id(const uint8_t* base, const IMAGE_NT_HEADERS* pe,
                                char out[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE]) {
    out[0] = '\0';
    const size_t image_size = (size_t)pe->OptionalHeader.SizeOfImage;
    if (pe->OptionalHeader.NumberOfRvaAndSizes > IMAGE_DIRECTORY_ENTRY_DEBUG) {
        const IMAGE_DATA_DIRECTORY dir =
            pe->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_DEBUG];
        if (dir.VirtualAddress != 0 && dir.Size >= sizeof(IMAGE_DEBUG_DIRECTORY) &&
            (size_t)dir.VirtualAddress <= image_size &&
            (size_t)dir.Size <= image_size - (size_t)dir.VirtualAddress) {
            const IMAGE_DEBUG_DIRECTORY* entries =
                (const IMAGE_DEBUG_DIRECTORY*)(base + dir.VirtualAddress);
            const size_t count = dir.Size / sizeof(IMAGE_DEBUG_DIRECTORY);
            for (size_t index = 0; index < count; ++index) {
                const IMAGE_DEBUG_DIRECTORY* entry = &entries[index];
                if (entry->Type != IMAGE_DEBUG_TYPE_CODEVIEW || entry->AddressOfRawData == 0 ||
                    entry->SizeOfData < 24 || (size_t)entry->AddressOfRawData > image_size ||
                    (size_t)entry->SizeOfData > image_size - (size_t)entry->AddressOfRawData)
                    continue;
                const uint8_t* cv = base + entry->AddressOfRawData;
                if (memcmp(cv, "RSDS", 4) == 0) {
                    hex_bytes(out, KEEL_DEBUG_IMAGE_BUILD_ID_SIZE, cv + 4, 20);
                    return;
                }
            }
        }
    }

    uint32_t fallback[4] = {
        (uint32_t)pe->FileHeader.TimeDateStamp,
        (uint32_t)pe->OptionalHeader.SizeOfImage,
        (uint32_t)pe->OptionalHeader.CheckSum,
        (uint32_t)pe->OptionalHeader.AddressOfEntryPoint,
    };
    hex_bytes(out, KEEL_DEBUG_IMAGE_BUILD_ID_SIZE, (const uint8_t*)fallback, sizeof(fallback));
}

static BOOL CALLBACK discover_images(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    const HMODULE module = GetModuleHandleW(NULL);
    if (!module) return TRUE;
    const IMAGE_DOS_HEADER* dos = (const IMAGE_DOS_HEADER*)module;
    if (dos->e_magic != IMAGE_DOS_SIGNATURE || dos->e_lfanew <= 0) return TRUE;
    const IMAGE_NT_HEADERS* pe = (const IMAGE_NT_HEADERS*)((const uint8_t*)dos + dos->e_lfanew);
    if (pe->Signature != IMAGE_NT_SIGNATURE || !pe->OptionalHeader.SizeOfImage) return TRUE;

    char path[MAX_PATH];
    const DWORD length = GetModuleFileNameA(module, path, MAX_PATH);
    const char* name = "<main>";
    if (length > 0 && length < MAX_PATH) {
        name = path;
        if (length >= KEEL_DEBUG_IMAGE_NAME_SIZE) {
            const char* basename = strrchr(path, '\\');
            if (basename && basename[1]) name = basename + 1;
        }
    }
    char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE];
    pe_extract_build_id((const uint8_t*)module, pe, build_id);
    (void)kova_debug_publish_image(name, (uintptr_t)module, pe->OptionalHeader.SizeOfImage, 0,
                                   build_id[0] ? build_id : NULL, KEEL_DEBUG_IMAGE_MAIN);
    return TRUE;
}
#else
static void discover_images(void) {}
#endif

#if !defined(_WIN32)
static pthread_once_t image_discovery_once = PTHREAD_ONCE_INIT;
#endif

void kova_pal_debug_discover_images(void) {
#if defined(_WIN32)
    (void)InitOnceExecuteOnce(&image_discovery_once, discover_images, NULL, NULL);
#else
    (void)pthread_once(&image_discovery_once, discover_images);
#endif
}

#if defined(__APPLE__)
static bool macho_extract_uuid(const struct mach_header* header, char out[33]) {
    if (!header) return false;
    const bool is64 = header->magic == MH_MAGIC_64;
    if (!is64 && header->magic != MH_MAGIC) return false;
    const size_t command_bytes = is64 ? sizeof(struct mach_header_64) : sizeof(struct mach_header);
    const uint8_t* cursor = (const uint8_t*)header + command_bytes;
    const uint8_t* end = cursor + header->sizeofcmds;
    for (uint32_t index = 0; index < header->ncmds; ++index) {
        if (cursor + sizeof(struct load_command) > end) break;
        const struct load_command* command = (const struct load_command*)cursor;
        if (command->cmdsize < sizeof(struct load_command) || command->cmdsize > (size_t)(end - cursor)) break;
        if (command->cmd == LC_UUID && command->cmdsize >= sizeof(struct uuid_command)) {
            const struct uuid_command* uuid = (const struct uuid_command*)command;
            hex_bytes(out, 33, uuid->uuid, sizeof(uuid->uuid));
            return true;
        }
        cursor += command->cmdsize;
    }
    return false;
}

static char g_keel_rt_abi_fp[64] = {0};
static pthread_once_t g_keel_rt_abi_once = PTHREAD_ONCE_INIT;

const char* keel_rt_abi_fingerprint(void);

static void init_keel_rt_abi_fingerprint(void) {
    Dl_info info;
    if (dladdr((const void*)&keel_rt_abi_fingerprint, &info) && info.dli_fbase) {
        char uuid[33] = {0};
        if (macho_extract_uuid((const struct mach_header*)info.dli_fbase, uuid)) {
            memcpy(g_keel_rt_abi_fp, uuid, 33);
            return;
        }
    }
    memcpy(g_keel_rt_abi_fp, "unknown", 8);
}

const char* keel_rt_abi_fingerprint(void) {
    (void)pthread_once(&g_keel_rt_abi_once, init_keel_rt_abi_fingerprint);
    return g_keel_rt_abi_fp;
}

static void keel_hardening_verify_dylib_abi(void) {
    Dl_info info;
    if (!dladdr((const void*)&keel_rt_abi_fingerprint, &info) || !info.dli_fbase) return;
    const struct mach_header* main_hdr = _dyld_get_image_header(0);
    if (!main_hdr || info.dli_fbase == (const void*)main_hdr || main_hdr->magic != MH_MAGIC_64) return;
    unsigned long sect_size = 0;
    const uint8_t* sect = getsectiondata((const struct mach_header_64*)main_hdr, "__DATA", "__keel_rt_abi", &sect_size);
    if (!sect || sect_size < 32) return;
    const char* actual = keel_rt_abi_fingerprint();
    if (strlen(actual) < 32) return;
    if (memcmp(sect, actual, 32) != 0) {
        char expected[33];
        memcpy(expected, sect, 32);
        expected[32] = '\0';
        char msg[512];
        int n = snprintf(msg, sizeof(msg),
                         "kova: fatal runtime ABI mismatch: executable expects libkova_rt.dylib ABI %.32s, "
                         "but loaded %.32s (%s)\nRebuild the Debug target or check DYLD_LIBRARY_PATH / RPATH.\n",
                         expected, actual, info.dli_fname ? info.dli_fname : "libkova_rt.dylib");
        if (n > 0) {
            size_t len = (size_t)n < sizeof(msg) ? (size_t)n : sizeof(msg) - 1;
            (void)write(STDERR_FILENO, msg, len);
        }
        _exit(126);
    }
}
#else
const char* keel_rt_abi_fingerprint(void) {
#ifdef KEEL_RT_ABI_HASH
    return KEEL_RT_ABI_HASH;
#else
    return "keel-rt-abi-v1";
#endif
}
#endif

#if !defined(_WIN32)
static void keel_hardening_raise_stack_rlimit(void) {
    const rlim_t target = (rlim_t)(32u * 1024u * 1024u);
    struct rlimit rl;
    if (getrlimit(RLIMIT_STACK, &rl) != 0) return;
    rlim_t desired = target;
    if (rl.rlim_max != RLIM_INFINITY && desired > rl.rlim_max) {
        desired = rl.rlim_max;
    }
    if (rl.rlim_cur != RLIM_INFINITY && rl.rlim_cur < desired) {
        rl.rlim_cur = desired;
        (void)setrlimit(RLIMIT_STACK, &rl);
    }
}
#endif

#if (defined(__GNUC__) || defined(__clang__)) && !defined(_WIN32)
__attribute__((constructor)) static void keel_debug_discover_images_at_init(void) {
    keel_hardening_raise_stack_rlimit();
#if defined(__APPLE__)
    keel_hardening_verify_dylib_abi();
#endif
    kova_pal_debug_discover_images();
}
#endif


#if defined(__GNUC__) && !defined(_WIN32)
typedef struct { uintptr_t previous, return_pc; } debug_frame_t;

static bool in_stack(uintptr_t frame, uintptr_t low, uintptr_t high) {
    return frame >= low && frame <= high && high - frame >= sizeof(debug_frame_t) &&
           frame % _Alignof(debug_frame_t) == 0;
}

uint64_t kova_pal_debug_report_pc(uintptr_t pc) {
#if defined(__arm64e__)
    return (uintptr_t)__builtin_ptrauth_strip((void*)pc, 0);
#else
    return pc;
#endif
}

bool kova_pal_debug_read_frame(void* buffer, uintptr_t frame, uintptr_t low, uintptr_t high) {
    debug_frame_t* out = buffer;
    if (high && !in_stack(frame, low, high)) return false;
#if defined(__linux__)
    if (!high) {
        /* Native Linux stack queries can allocate (especially for main).
         * A kernel copy stops at unreadable memory without faulting here. */
        struct iovec local = {out, sizeof(*out)};
        struct iovec remote = {(void*)frame, sizeof(*out)};
        return syscall(SYS_process_vm_readv, getpid(), &local, 1UL, &remote, 1UL, 0UL) ==
               (ssize_t)sizeof(*out);
    }
#else
    if (!high) return false;
#endif
    memcpy(out, (const void*)frame, sizeof(*out));
    return true;
}

#else
uint64_t kova_pal_debug_report_pc(uintptr_t pc) { return pc; }
bool kova_pal_debug_read_frame(void* buffer, uintptr_t frame, uintptr_t low, uintptr_t high) {
    (void)buffer; (void)frame; (void)low; (void)high;
    return false;
}
#endif

uint64_t kova_pal_debug_thread_id(void) {
#if defined(__APPLE__)
    uint64_t tid = 0;
    if (pthread_threadid_np(NULL, &tid) == 0) return tid;
#elif defined(__linux__)
    return (uint64_t)syscall(SYS_gettid);
#endif
#if !defined(__linux__)
    keel_os_thread_id_t native = keel_os_thread_id();
    uint64_t raw = 0;
    _Static_assert(sizeof(native) <= sizeof(raw), "unsupported thread ID width");
    memcpy(&raw, &native, sizeof(native));
    return raw;
#endif
}

#if defined(__GNUC__) && !defined(_WIN32)
bool kova_pal_debug_stack_bounds(uintptr_t frame, uintptr_t* low, uintptr_t* high) {
    keel_machine_ctx_t stack;
    stack.stack_bytes = 0;
#if defined(__APPLE__)
    pthread_t self = pthread_self();
    *high = (uintptr_t)pthread_get_stackaddr_np(self);
    *low = *high - pthread_get_stacksize_np(self);
    /* The original pthread stack stays the same when a virtual stack runs.
     * Avoid even touching runtime TLS on a cold native thread. */
    if (!in_stack(frame, *low, *high)) keel_carrier_copy_stack_bounds(&stack);
#elif defined(__linux__)
    /* The statically linked Linux runtime has loader-initialized TLS. */
    keel_carrier_copy_stack_bounds(&stack);
#endif
    (void)frame;
    if (!stack.stack_bytes) return false;
    *low = (uintptr_t)stack.stack_bottom;
    *high = *low + stack.stack_bytes;
    return true;
}
#endif

#if !defined(_WIN32)
static bool start_symbolizer(char* const argv[], const int fds[2], pid_t* pid) {
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attrs;
    bool attrs_ready = false;
    if (posix_spawn_file_actions_init(&actions)) return false;
    int err = posix_spawn_file_actions_addclose(&actions, fds[0]);
    if (!err) err = posix_spawn_file_actions_adddup2(&actions, fds[1], STDOUT_FILENO);
    if (!err && fds[1] != STDOUT_FILENO) err = posix_spawn_file_actions_addclose(&actions, fds[1]);
    if (!err) err = posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    if (!err) {
        err = posix_spawnattr_init(&attrs);
        if (!err) attrs_ready = true;
    }
    if (!err) err = posix_spawnattr_setpgroup(&attrs, 0);
    if (!err) err = posix_spawnattr_setflags(&attrs, POSIX_SPAWN_SETPGROUP);
#if defined(__APPLE__)
    char** env = *_NSGetEnviron();
#else
    char** env = environ;
#endif
    if (!err) err = posix_spawnp(pid, argv[0], &actions, &attrs, argv, env);
    if (attrs_ready) posix_spawnattr_destroy(&attrs);
    posix_spawn_file_actions_destroy(&actions);
    return err == 0;
}

static int32_t read_symbolizer(char* const argv[], char* result, size_t size) {
    if (!result || size == 0) return -1;

    int fds[2];
    if (pipe(fds)) return -1;

    pid_t pid;
    bool started = fcntl(fds[0], F_SETFD, FD_CLOEXEC) == 0 &&
                   fcntl(fds[1], F_SETFD, FD_CLOEXEC) == 0 &&
                   start_symbolizer(argv, fds, &pid);
    close(fds[1]);
    if (!started) {
        close(fds[0]);
        return -1;
    }

    size_t used = 0;
    const size_t max_bytes = size - 1 < (size_t)INT32_MAX ? size - 1 : (size_t)INT32_MAX;
    char chunk[256];
    ssize_t n;
    do {
        n = read(fds[0], chunk, sizeof(chunk));
        if (n > 0) {
            size_t space = max_bytes - used;
            size_t copied = (size_t)n < space ? (size_t)n : space;
            if (copied > 0) {
                memcpy(result + used, chunk, copied);
                used += copied;
            }
        }
    } while (n > 0 || (n < 0 && errno == EINTR));
    close(fds[0]);
    if (n < 0) kova_posix_kill_process_tree(pid, SIGKILL);

    int status;
    pid_t waited;
    do {
        waited = waitpid(pid, &status, 0);
    } while (waited < 0 && errno == EINTR);
    if (n < 0 || waited != pid || !WIFEXITED(status) || WEXITSTATUS(status) != 0) return -1;

    result[used] = '\0';
    return (int32_t)used;
}

int32_t kova_pal_debug_offline(const char* path, uint64_t base, uint64_t address, char* out, size_t size) {
    if (!path || !*path || !out || size == 0) return -1;
    char addr[2 + 16 + 1];
#if defined(__APPLE__)
#if defined(__aarch64__)
    char arch[] = "arm64";
#else
    char arch[] = "x86_64";
#endif
    char load[sizeof(addr)];
    snprintf(load, sizeof(load), "0x%" PRIx64, base);
    snprintf(addr, sizeof(addr), "0x%" PRIx64, address);
    char* argv[] = {"atos", "-arch", arch, "-o", (char*)path, "-l", load, addr, NULL};
#else
    snprintf(addr, sizeof(addr), "0x%" PRIx64, address - base);
    char* argv[] = {"llvm-symbolizer", "--relative-address", "--no-inlines", "--pretty-print",
                    "--obj", (char*)path, addr, NULL};
#endif
    return read_symbolizer(argv, out, size);
}
#endif


#if defined(_WIN32)
int32_t kova_pal_debug_offline(const char* path, uint64_t base, uint64_t address, char* out, size_t size) {
    (void)path; (void)base; (void)address; (void)out; (void)size;
    return -1;
}
#endif

bool kova_pal_debug_live(uint64_t pc, uintptr_t addresses[3]) {
#if defined(_WIN32)
    (void)pc;
    (void)addresses;
    return false;
#else
    Dl_info info;
    if (pc > UINTPTR_MAX || !dladdr((void*)(uintptr_t)pc, &info)) return false;
    addresses[0] = (uintptr_t)info.dli_fname;
    addresses[1] = (uintptr_t)info.dli_sname;
    addresses[2] = (uintptr_t)info.dli_fbase;
    return true;
#endif
}

uint32_t kova_pal_debug_symbol_flags(void) {
#if defined(_WIN32)
    return 1;
#elif defined(__linux__)
    return 2;
#else
    return 0;
#endif
}

#if defined(__linux__)
#include "kova/runtime/rt_obs_stub.h"
#pragma weak keel_obs_record_global_invariant_fatal
#endif

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#elif defined(_MSC_VER)
__declspec(noinline)
#endif
void keel_sim_cap_invariant_fatal(uint32_t site_id, uint32_t build_id_fold32,
                                  uint64_t chaos_seed, uint64_t transcript_hash,
                                  uint64_t lhs_val, uint64_t rhs_val) {
#if defined(__linux__)
    if (keel_obs_record_global_invariant_fatal) {
        keel_obs_record_global_invariant_fatal(site_id, build_id_fold32, chaos_seed,
                                              transcript_hash, lhs_val, rhs_val);
    }
#else
    (void)site_id;
    (void)build_id_fold32;
    (void)chaos_seed;
    (void)transcript_hash;
    (void)lhs_val;
    (void)rhs_val;
#endif
}


#include "kova/runtime/rt_host_os.h"
#if defined(_WIN32)
#include "rt_windows_utf8.h"
#include <io.h>
#else
#include <dirent.h>
#include <poll.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#if defined(__APPLE__)
#include <libproc.h>
#endif
#endif
#include <sys/stat.h>

#if defined(_WIN32)
static char *host_utf8(const wchar_t *wide) {
    const int size = host_utf8_size(wide);
    if (!size) return NULL;
    char *text = malloc((size_t)size);
    if (!text) return NULL;
    if (!host_utf8_write(wide, text, size)) {
        free(text);
        return NULL;
    }
    return text;
}

static char *host_windows_path(wchar_t *wide, DWORD length, DWORD capacity) {
    if (!length || length >= capacity) return NULL;
    return host_utf8(wide);
}

static char *host_handle_path(HANDLE file) {
    wchar_t path[32768];
    const DWORD size = GetFinalPathNameByHandleW(file, path, 32768, FILE_NAME_NORMALIZED);
    return host_windows_path(path, size, 32768);
}

static bool host_attributes(const char *path, WIN32_FILE_ATTRIBUTE_DATA *info) {
    wchar_t *wide = host_wide(path);
    if (!wide) return false;
    const BOOL result = GetFileAttributesExW(wide, GetFileExInfoStandard, info);
    free(wide);
    return result != 0;
}
#endif

#if defined(__linux__)
static char *host_readlink(const char *path) {
    char data[PATH_MAX];
    const ssize_t size = readlink(path, data, sizeof(data));
    if (size <= 0 || (size_t)size == sizeof(data)) return NULL;
    return strndup(data, (size_t)size);
}
#endif

char *kova_pal_host_executable(void) {
#if defined(_WIN32)
    wchar_t path[32768];
    const DWORD size = GetModuleFileNameW(NULL, path, 32768);
    return host_windows_path(path, size, 32768);
#elif defined(__APPLE__)
    char path[PATH_MAX];
    uint32_t size = sizeof(path);
    if (_NSGetExecutablePath(path, &size) != 0) return NULL;
    return strdup(path);
#else
    return host_readlink("/proc/self/exe");
#endif
}

char *kova_pal_host_stdout_path(void) {
#if defined(_WIN32)
    return host_handle_path(GetStdHandle(STD_OUTPUT_HANDLE));
#elif defined(__APPLE__)
    struct vnode_fdinfowithpath info;
    if (proc_pidfdinfo(getpid(), STDOUT_FILENO, PROC_PIDFDVNODEPATHINFO,
                       &info, (int)sizeof(info)) != (int)sizeof(info)) return NULL;
    const char *path = info.pvip.vip_path;
    return strndup(path, sizeof(info.pvip.vip_path));
#else
    return host_readlink("/proc/self/fd/1");
#endif
}

char *kova_pal_host_realpath(const char *path) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return NULL;
    const HANDLE file = CreateFileW(wide, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                    NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    free(wide);
    if (file == INVALID_HANDLE_VALUE) return NULL;
    char *result = host_handle_path(file);
    CloseHandle(file);
    return result;
#else
    return realpath(path, NULL);
#endif
}

char *kova_pal_host_resolve_leaf(const char *path, int32_t *is_link) {
    *is_link = 0;
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return NULL;
    const HANDLE file = CreateFileW(wide, FILE_READ_ATTRIBUTES,
                                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                    NULL, OPEN_EXISTING,
                                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    free(wide);
    if (file == INVALID_HANDLE_VALUE) return NULL;
    FILE_ATTRIBUTE_TAG_INFO info;
    char *result = NULL;
    if (GetFileInformationByHandleEx(file, FileAttributeTagInfo, &info, sizeof(info))) {
        *is_link = (info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
        if (!*is_link) result = host_handle_path(file);
    }
    CloseHandle(file);
    return result;
#else
    struct stat info;
    if (lstat(path, &info) != 0) return NULL;
    *is_link = S_ISLNK(info.st_mode) != 0;
    if (*is_link) return NULL;
    return strdup(path);
#endif
}

int64_t keel_rt_host_file_stamp(const char *path) {
#if defined(_WIN32)
    WIN32_FILE_ATTRIBUTE_DATA info;
    if (!host_attributes(path, &info)) return 0;
    return (int64_t)(((uint64_t)info.ftLastWriteTime.dwHighDateTime << 32) |
                     info.ftLastWriteTime.dwLowDateTime);
#else
    struct stat info;
    if (stat(path, &info) != 0) return 0;
#if defined(__APPLE__)
    const struct timespec stamp = info.st_mtimespec;
#else
    const struct timespec stamp = info.st_mtim;
#endif
    return (int64_t)((uint64_t)stamp.tv_sec * 1000000000 + (uint64_t)stamp.tv_nsec);
#endif
}

int64_t keel_rt_host_file_size(const char *path) {
#if defined(_WIN32)
    WIN32_FILE_ATTRIBUTE_DATA info;
    if (!host_attributes(path, &info) || (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)) return 0;
    return (int64_t)(((uint64_t)info.nFileSizeHigh << 32) | info.nFileSizeLow);
#else
    struct stat info;
    return stat(path, &info) == 0 && S_ISREG(info.st_mode) ? info.st_size : 0;
#endif
}

FILE *kova_pal_host_open_binary(const char *path) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return NULL;
    FILE *file = _wfopen(wide, L"rb");
    free(wide);
    return file;
#else
    return fopen(path, "rb");
#endif
}

int64_t kova_pal_host_regular_size(FILE *file) {
#if defined(_WIN32)
    struct _stat64 info;
    return _fstat64(_fileno(file), &info) == 0 && (info.st_mode & _S_IFMT) == _S_IFREG
        ? info.st_size : -1;
#else
    struct stat info;
    return fstat(fileno(file), &info) == 0 && S_ISREG(info.st_mode) ? info.st_size : -1;
#endif
}

void *kova_pal_host_map_binary(FILE *file, size_t size) {
#if defined(_WIN32)
    (void)file; (void)size;
    return NULL;
#else
    void *data = mmap(NULL, size, PROT_READ, MAP_PRIVATE, fileno(file), 0);
    return data == MAP_FAILED ? NULL : data;
#endif
}

void kova_pal_host_unmap_binary(void *data, size_t size) {
#if defined(_WIN32)
    (void)data; (void)size;
#else
    munmap(data, size);
#endif
}

int keel_rt_host_executable_access(const char *path) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return -1;
    const int status = _waccess(wide, 0);
    free(wide);
    return status;
#else
    return access(path, X_OK);
#endif
}

int kova_pal_host_windows_seal(const char *path) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return -1;
    const DWORD attrs = GetFileAttributesW(wide);
    const bool ok = attrs != INVALID_FILE_ATTRIBUTES &&
                    SetFileAttributesW(wide, attrs | FILE_ATTRIBUTE_READONLY);
    free(wide);
    return ok ? 0 : -1;
#else
    (void)path;
    return -1;
#endif
}

int32_t kova_pal_host_mode(const char *path) {
#if defined(_WIN32)
    (void)path;
    return -1;
#else
    struct stat info;
    return stat(path, &info) == 0 ? (int32_t)info.st_mode : -1;
#endif
}

int32_t kova_pal_host_chmod(const char *path, uint32_t mode) {
#if defined(_WIN32)
    (void)path; (void)mode;
    return -1;
#else
    return chmod(path, (mode_t)mode);
#endif
}

int64_t keel_rt_host_lock_file(const char *path) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return 0;
    HANDLE file = CreateFileW(wide, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                              NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    free(wide);
    if (file == INVALID_HANDLE_VALUE) return 0;
    OVERLAPPED range = {0};
    if (!LockFileEx(file, LOCKFILE_EXCLUSIVE_LOCK, 0, MAXDWORD, MAXDWORD, &range)) {
        CloseHandle(file);
        return 0;
    }
    return (int64_t)(intptr_t)file;
#else
    int file = open(path, O_CREAT | O_RDWR | O_CLOEXEC, 0644);
    if (file < 0) return 0;
    int result;
    do {
        result = flock(file, LOCK_EX);
    } while (result != 0 && errno == EINTR);
    if (result != 0) {
        close(file);
        return 0;
    }
    return (int64_t)file + 1;
#endif
}

void keel_rt_host_unlock_file(int64_t lock) {
    if (!lock) return;
#if defined(_WIN32)
    CloseHandle((HANDLE)(intptr_t)lock);
#else
    close((int)(lock - 1));
#endif
}

#if defined(_WIN32)
typedef struct {
    HANDLE search;
    WIN32_FIND_DATAW entry;
    bool first;
} host_dir_t;
#else
typedef DIR host_dir_t;
#endif

int64_t keel_rt_host_dir_open(const char *path) {
#if defined(_WIN32)
    WIN32_FILE_ATTRIBUTE_DATA info;
    if (!host_attributes(path, &info) || !(info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)) return 0;
    wchar_t *wide = host_wide(path);
    if (!wide) return 0;
    const size_t size = wcslen(wide);
    wchar_t *pattern = realloc(wide, (size + 3) * sizeof(*wide));
    if (!pattern) {
        free(wide);
        return 0;
    }
    if (size && (pattern[size - 1] == L'/' || pattern[size - 1] == L'\\')) {
        memcpy(pattern + size, L"*", sizeof(L"*"));
    } else {
        memcpy(pattern + size, L"\\*", sizeof(L"\\*"));
    }
    host_dir_t *dir = malloc(sizeof(*dir));
    if (dir) {
        dir->search = FindFirstFileW(pattern, &dir->entry);
        dir->first = true;
        if (dir->search == INVALID_HANDLE_VALUE && GetLastError() != ERROR_FILE_NOT_FOUND) {
            free(dir);
            dir = NULL;
        }
    }
    free(pattern);
#else
    host_dir_t *dir = opendir(path);
#endif
    return (int64_t)(intptr_t)dir;
}

char *kova_pal_host_dir_next(int64_t directory, int64_t *kind_out) {
    host_dir_t *dir = (host_dir_t *)(intptr_t)directory;
#if defined(_WIN32)
    if (dir->search == INVALID_HANDLE_VALUE) {
        *kind_out = 0;
        return NULL;
    }
    if (!dir->first && !FindNextFileW(dir->search, &dir->entry)) {
        *kind_out = GetLastError() == ERROR_NO_MORE_FILES ? 0 : -1;
        return NULL;
    }
    dir->first = false;
    const DWORD attrs = dir->entry.dwFileAttributes;
    const int kind = (attrs & FILE_ATTRIBUTE_REPARSE_POINT) ? KEEL_HOST_ENTRY_LINK
                   : (attrs & FILE_ATTRIBUTE_DIRECTORY) ? KEEL_HOST_ENTRY_DIR
                   : KEEL_HOST_ENTRY_FILE;
    char *name = host_utf8(dir->entry.cFileName);
#else
    errno = 0;
    const struct dirent *entry = readdir(dir);
    if (!entry) {
        *kind_out = errno ? -1 : 0;
        return NULL;
    }
    const int kind = entry->d_type == DT_LNK ? KEEL_HOST_ENTRY_LINK
                   : entry->d_type == DT_DIR ? KEEL_HOST_ENTRY_DIR
                   : entry->d_type == DT_REG ? KEEL_HOST_ENTRY_FILE
                   : entry->d_type == DT_UNKNOWN ? KEEL_HOST_ENTRY_UNKNOWN
                   : KEEL_HOST_ENTRY_OTHER;
    char *name = strdup(entry->d_name);
#endif
    *kind_out = name ? kind : -1;
    return name;
}

void keel_rt_host_dir_close(int64_t directory) {
    host_dir_t *dir = (host_dir_t *)(intptr_t)directory;
#if defined(_WIN32)
    if (dir->search != INVALID_HANDLE_VALUE) FindClose(dir->search);
    free(dir);
#else
    closedir(dir);
#endif
}

int keel_rt_host_dir_fd(int64_t directory) {
#if defined(_WIN32)
    (void)directory;
    return -1;
#else
    return dirfd((host_dir_t *)(intptr_t)directory);
#endif
}

void keel_rt_host_dir_rewind(int64_t directory) {
#if defined(_WIN32)
    (void)directory;
#else
    rewinddir((host_dir_t *)(intptr_t)directory);
#endif
}

int keel_rt_host_file_identity(const char *path, int fd, int follow, uint64_t fields[4]) {
#if defined(_WIN32)
    (void)path;
    (void)fd;
    (void)follow;
    (void)fields;
    return -1;
#else
    struct stat info;
    const int status = fd >= 0 ? fstat(fd, &info)
                     : follow ? stat(path, &info)
                     : lstat(path, &info);
    if (status != 0) return -1;
    fields[0] = (uint64_t)info.st_dev;
    fields[1] = (uint64_t)info.st_ino;
    fields[2] = (uint64_t)info.st_uid;
    fields[3] = (uint64_t)info.st_mode;
    return 0;
#endif
}

#if defined(_WIN32)
static int host_windows_setenv(const char *key, const char *value) {
    wchar_t *wide_key = host_wide(key);
    wchar_t *wide_value = value ? host_wide(value) : NULL;
    int result = EINVAL;
    if (wide_key && (!value || wide_value)) {
        static SRWLOCK lock = SRWLOCK_INIT;
        AcquireSRWLockExclusive(&lock);
        const wchar_t *ch = wide_key;
        while (*ch && *ch <= 0x7f) ++ch;
        /* Keep legacy CRT consumers in sync for ASCII keys. Write the Win32
         * environment last so it preserves the full value, including empty. */
        if (!*ch) (void)_wputenv_s(wide_key, wide_value ? wide_value : L"");
        if (SetEnvironmentVariableW(wide_key, wide_value) ||
            (!value && GetLastError() == ERROR_ENVVAR_NOT_FOUND)) result = 0;
        ReleaseSRWLockExclusive(&lock);
    }
    free(wide_value);
    free(wide_key);
    return result;
}
#endif

int32_t kova_pal_host_setenv(const char *key, const char *value) {
#if defined(_WIN32)
    return host_windows_setenv(key, value);
#else
    return value ? setenv(key, value, 1) : unsetenv(key);
#endif
}

uintptr_t keel_rt_host_environ(void) {
#if defined(_WIN32)
    return (uintptr_t)_environ;
#elif defined(__APPLE__)
    return (uintptr_t)*_NSGetEnviron();
#else
    return (uintptr_t)environ;
#endif
}

int64_t kova_pal_host_read(int fd, void *bytes, uint32_t count) {
#if defined(_WIN32)
    return _read(fd, bytes, (unsigned int)count);
#else
    const ssize_t got = read(fd, bytes, count);
    return got < 0 && errno == EINTR ? -2 : got;
#endif
}

int64_t kova_pal_host_write(int fd, const char *text, uint32_t count) {
#if defined(_WIN32)
    return _write(fd, text, (unsigned int)count);
#else
    const ssize_t wrote = write(fd, text, count);
    return wrote < 0 && errno == EINTR ? -2 : wrote;
#endif
}

void keel_rt_host_binary_stdio(void) {
#if defined(_WIN32)
    _setmode(0, _O_BINARY);
    _setmode(1, _O_BINARY);
#endif
}

int keel_rt_host_socket_error(void) {
#if defined(_WIN32)
    return WSAGetLastError();
#else
    return errno;
#endif
}

int keel_rt_host_accept_retry(int error) {
#if defined(_WIN32)
    return error == WSAECONNABORTED || error == WSAECONNRESET;
#else
    return error == ECONNABORTED || error == ECONNRESET;
#endif
}

int64_t kova_pal_host_unix_start(const char *path) {
#if defined(_WIN32)
    (void)path;
    return -1;
#else
    struct sockaddr_un address = {0};
    const size_t length = strlen(path);
    if (!length || length >= sizeof(address.sun_path)) return -1;
    const socklen_t size = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + length + 1);
    address.sun_family = AF_UNIX;
#if defined(__APPLE__)
    address.sun_len = (uint8_t)size;
#endif
    memcpy(address.sun_path, path, length + 1);
#if defined(__linux__)
    const int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
#else
    const int fd = socket(AF_UNIX, SOCK_STREAM, 0);
#endif
    if (fd < 0) return -1;
#if !defined(__linux__)
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) < 0) goto fail;
#endif
#ifdef SO_NOSIGPIPE
    const int enabled = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) != 0) goto fail;
#endif
    if (connect(fd, (const struct sockaddr *)&address, size) == 0) return (int64_t)fd + 1;
    if (errno == EINPROGRESS) return -(int64_t)fd - 2;
#if !defined(__linux__) || defined(SO_NOSIGPIPE)
fail:
#endif
    close(fd);
    return -1;
#endif
}


bool kova_pal_host_unix_connected(int fd) {
#if defined(_WIN32)
    (void)fd;
    return false;
#else
    int error = 0;
    socklen_t size = sizeof(error);
    return getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &size) == 0 && error == 0;
#endif
}

int32_t kova_pal_host_poll(int fd, bool writing, int32_t timeout_ms) {
#if defined(_WIN32)
    (void)fd; (void)writing; (void)timeout_ms;
    return 0;
#else
    const short events = writing ? POLLOUT : POLLIN;
    struct pollfd ready = {.fd = fd, .events = events};
    const int status = poll(&ready, 1, timeout_ms);
    if (status < 0 && errno == EINTR) return -2;
    return status > 0 && (ready.revents & (events | POLLHUP)) ? 1 : 0;
#endif
}

int64_t kova_pal_host_unix_io(int fd, void *data, size_t length, bool writing) {
#if defined(_WIN32)
    (void)fd; (void)data; (void)length; (void)writing;
    return -1;
#else
#ifdef MSG_NOSIGNAL
    const int flags = MSG_NOSIGNAL;
#else
    const int flags = 0;
#endif
    const ssize_t count = writing ? send(fd, data, length, flags) : recv(fd, data, length, 0);
    if (count < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) return -2;
    return count;
#endif
}

int kova_pal_host_windows_audit(const char *path, const char *record, int64_t length) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return -1;
    const HANDLE file = CreateFileW(wide, GENERIC_WRITE | FILE_READ_ATTRIBUTES,
                                    FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_ALWAYS,
                                    FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    free(wide);
    if (file == INVALID_HANDLE_VALUE) return -1;
    BY_HANDLE_FILE_INFORMATION info;
    // Use the append offset while retaining the write access needed to flush.
    OVERLAPPED append = {0};
    append.Offset = MAXDWORD;
    append.OffsetHigh = MAXDWORD;
    DWORD count = 0;
    const bool written = GetFileType(file) == FILE_TYPE_DISK &&
                         GetFileInformationByHandle(file, &info) &&
                         !(info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT)) &&
                         WriteFile(file, record, (DWORD)length, &count, &append) &&
                         count == (DWORD)length && FlushFileBuffers(file);
    const bool closed = CloseHandle(file) != 0;
    return written && closed ? 0 : -1;
#else
    (void)path; (void)record; (void)length;
    return -1;
#endif
}

int32_t kova_pal_host_sidecar_open(const char *path) {
#if defined(_WIN32)
    (void)path;
    return -1;
#else
    return openat(AT_FDCWD, path,
                  O_WRONLY | O_APPEND | O_CREAT | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW, 0600);
#endif
}

int32_t kova_pal_host_audit_sync(int fd) {
#if defined(_WIN32)
    (void)fd;
    return -1;
#else
    return fsync(fd);
#endif
}

bool kova_pal_host_audit_regular(int fd) {
#if defined(_WIN32)
    (void)fd;
    return false;
#else
    struct stat info;
    return fstat(fd, &info) == 0 && S_ISREG(info.st_mode);
#endif
}

int keel_rt_host_unlink(const char *path) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return -1;
    const int status = _wunlink(wide);
    const int error = errno;
    free(wide);
    errno = error;
    return status;
#else
    return unlink(path);
#endif
}

#if defined(_WIN32)
typedef BOOL (WINAPI *win_get_pmem_info_fn)(HANDLE, PPROCESS_MEMORY_COUNTERS, DWORD);
static INIT_ONCE win_pmem_once = INIT_ONCE_STATIC_INIT;
static win_get_pmem_info_fn win_get_pmem_info;

static BOOL CALLBACK init_win_pmem(PINIT_ONCE once, PVOID arg, PVOID *context) {
    (void)once;
    (void)arg;
    (void)context;
    HMODULE kernel32 = GetModuleHandleW(L"kernel32.dll");
    FARPROC symbol = kernel32 ? GetProcAddress(kernel32, "K32GetProcessMemoryInfo") : NULL;
    if (!symbol) {
        HMODULE psapi = LoadLibraryExW(L"psapi.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
        if (psapi) {
            symbol = GetProcAddress(psapi, "GetProcessMemoryInfo");
            if (!symbol) FreeLibrary(psapi);
        }
    }
    if (symbol) memcpy(&win_get_pmem_info, &symbol, sizeof(symbol));
    return TRUE;
}
#endif

uint64_t keel_rt_host_rss_bytes(void) {
#if defined(__APPLE__)
    mach_task_basic_info_data_t info;
    mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
    if (task_info(mach_task_self(), MACH_TASK_BASIC_INFO, (task_info_t)&info, &count) == KERN_SUCCESS) {
        return (uint64_t)info.resident_size;
    }
    return 0;
#elif defined(__linux__)
    FILE *file = fopen("/proc/self/statm", "r");
    if (!file) return 0;
    unsigned long long total_pages = 0;
    unsigned long long resident_pages = 0;
    const int matched = fscanf(file, "%llu %llu", &total_pages, &resident_pages);
    fclose(file);
    if (matched != 2) return 0;
    const long page_size = sysconf(_SC_PAGESIZE);
    if (page_size <= 0) return 0;
    return (uint64_t)resident_pages * (uint64_t)page_size;
#elif defined(_WIN32)
    InitOnceExecuteOnce(&win_pmem_once, init_win_pmem, NULL, NULL);
    if (!win_get_pmem_info) return 0;
    PROCESS_MEMORY_COUNTERS pmc;
    memset(&pmc, 0, sizeof(pmc));
    pmc.cb = sizeof(pmc);
    if (!win_get_pmem_info(GetCurrentProcess(), &pmc, sizeof(pmc))) return 0;
    return (uint64_t)pmc.WorkingSetSize;
#else
    return 0;
#endif
}

int64_t keel_rt_host_get_pid(void) {
#if defined(_WIN32)
    return (int64_t)GetCurrentProcessId();
#else
    return (int64_t)getpid();
#endif
}

int keel_rt_host_chdir(const char *path) {
    if (!path || !*path) return -1;
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return -1;
    const int status = _wchdir(wide);
    free(wide);
    return status;
#else
    return chdir(path);
#endif
}

extern void keel_rt_set_args(int argc, char **argv);

void keel_rt_host_set_args(int32_t argc, uintptr_t argv) {
    keel_rt_set_args((int)argc, (char **)argv);
}

void keel_rt_host_sleep_ms(int64_t ms) {
    if (ms <= 0) return;
#if defined(_WIN32)
    Sleep((DWORD)(ms > 0x7fffffff ? 0x7fffffff : ms));
#else
    struct timespec ts;
    ts.tv_sec = (time_t)(ms / 1000);
    ts.tv_nsec = (long)((ms % 1000) * 1000000L);
    while (nanosleep(&ts, &ts) < 0 && errno == EINTR) {}
#endif
}

static volatile sig_atomic_t g_daemon_stop_requested = 0;
static atomic_int g_daemon_in_server = 0;

#if !defined(_WIN32)
static void daemon_signal_handler(int sig) {
    (void)sig;
    g_daemon_stop_requested = 1;
}
#endif

void keel_rt_host_daemon_install_signals(void) {
    g_daemon_stop_requested = 0;
#if !defined(_WIN32)
    signal(SIGPIPE, SIG_IGN);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = daemon_signal_handler;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    (void)sigaction(SIGINT, &sa, NULL);
    (void)sigaction(SIGTERM, &sa, NULL);
#endif
}

int keel_rt_host_daemon_stop_requested(void) {
    return g_daemon_stop_requested != 0 ? 1 : 0;
}

void keel_rt_host_daemon_set_in_server(int active) {
    atomic_store_explicit(&g_daemon_in_server, active ? 1 : 0, memory_order_release);
}

int keel_rt_host_daemon_in_server(void) {
    return atomic_load_explicit(&g_daemon_in_server, memory_order_acquire);
}

#if defined(_WIN32)
typedef BOOL (WINAPI *win_open_process_token_fn)(HANDLE, DWORD, PHANDLE);
typedef BOOL (WINAPI *win_get_token_info_fn)(HANDLE, TOKEN_INFORMATION_CLASS, LPVOID, DWORD, PDWORD);
typedef BOOL (WINAPI *win_equal_sid_fn)(PSID, PSID);

static INIT_ONCE win_uds_once = INIT_ONCE_STATIC_INIT;
static bool win_wsa_ready = false;
static win_open_process_token_fn win_open_process_token;
static win_get_token_info_fn win_get_token_info;
static win_equal_sid_fn win_equal_sid;

static BOOL CALLBACK init_win_uds(PINIT_ONCE once, PVOID arg, PVOID *context) {
    (void)once;
    (void)arg;
    (void)context;
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) == 0) win_wsa_ready = true;
    HMODULE advapi = LoadLibraryExW(L"advapi32.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (advapi) {
        FARPROC p1 = GetProcAddress(advapi, "OpenProcessToken");
        FARPROC p2 = GetProcAddress(advapi, "GetTokenInformation");
        FARPROC p3 = GetProcAddress(advapi, "EqualSid");
        if (p1 && p2 && p3) {
            memcpy(&win_open_process_token, &p1, sizeof(p1));
            memcpy(&win_get_token_info, &p2, sizeof(p2));
            memcpy(&win_equal_sid, &p3, sizeof(p3));
        } else {
            FreeLibrary(advapi);
        }
    }
    return TRUE;
}

static bool win_ensure_uds_ready(void) {
    InitOnceExecuteOnce(&win_uds_once, init_win_uds, NULL, NULL);
    return win_wsa_ready;
}

static bool win_read_token_user(HANDLE token, PTOKEN_USER *user_out) {
    *user_out = NULL;
    DWORD needed = 0;
    if (win_get_token_info(token, TokenUser, NULL, 0, &needed) ||
        GetLastError() != ERROR_INSUFFICIENT_BUFFER || needed == 0) {
        return false;
    }
    PTOKEN_USER info = (PTOKEN_USER)malloc(needed);
    if (!info) return false;
    if (!win_get_token_info(token, TokenUser, info, needed, &needed)) {
        free(info);
        return false;
    }
    *user_out = info;
    return true;
}

static bool win_same_user_pid(DWORD peer_pid) {
    if (!win_open_process_token || !win_get_token_info || !win_equal_sid) return false;
    HANDLE self_tok = NULL;
    HANDLE peer_proc = NULL;
    HANDLE peer_tok = NULL;
    PTOKEN_USER self_user = NULL;
    PTOKEN_USER peer_user = NULL;
    bool ok = false;

    if (!win_open_process_token(GetCurrentProcess(), TOKEN_QUERY, &self_tok)) goto done;
    if (!win_read_token_user(self_tok, &self_user)) goto done;
    peer_proc = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, peer_pid);
    if (!peer_proc) goto done;
    if (!win_open_process_token(peer_proc, TOKEN_QUERY, &peer_tok)) goto done;
    if (!win_read_token_user(peer_tok, &peer_user)) goto done;
    ok = win_equal_sid(self_user->User.Sid, peer_user->User.Sid) != 0;

done:
    free(peer_user);
    free(self_user);
    if (peer_tok) CloseHandle(peer_tok);
    if (peer_proc) CloseHandle(peer_proc);
    if (self_tok) CloseHandle(self_tok);
    return ok;
}

static bool daemon_ensure_parent_dirs_win(const char *path) {
    size_t len = strlen(path);
    const char *last_sep = NULL;
    for (size_t i = 0; i < len; ++i) {
        if (path[i] == '/' || path[i] == '\\') last_sep = path + i;
    }
    if (!last_sep || last_sep == path) return true;
    size_t parent_len = (size_t)(last_sep - path);
    char *buf = malloc(parent_len + 1);
    if (!buf) return false;
    memcpy(buf, path, parent_len);
    buf[parent_len] = '\0';

    size_t start = 0;
    if (parent_len >= 2 &&
        ((buf[0] >= 'A' && buf[0] <= 'Z') || (buf[0] >= 'a' && buf[0] <= 'z')) &&
        buf[1] == ':') {
        start = (parent_len >= 3 && (buf[2] == '/' || buf[2] == '\\')) ? 3 : 2;
    } else if (buf[0] == '/' || buf[0] == '\\') {
        start = 1;
    }

    bool ok = true;
    for (size_t i = start; i <= parent_len; ++i) {
        if (buf[i] == '/' || buf[i] == '\\' || buf[i] == '\0') {
            if (i == start && (buf[i] == '/' || buf[i] == '\\')) continue;
            const char saved = buf[i];
            buf[i] = '\0';
            wchar_t *wide = host_wide(buf);
            if (!wide) {
                ok = false;
                break;
            }
            if (!CreateDirectoryW(wide, NULL)) {
                DWORD err = GetLastError();
                if (err != ERROR_ALREADY_EXISTS) {
                    DWORD attrs = GetFileAttributesW(wide);
                    if (attrs == INVALID_FILE_ATTRIBUTES || !(attrs & FILE_ATTRIBUTE_DIRECTORY)) {
                        free(wide);
                        ok = false;
                        break;
                    }
                }
            }
            free(wide);
            buf[i] = saved;
        }
    }
    free(buf);
    return ok;
}

static bool daemon_socket_is_active_win(const char *path) {
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    const size_t len = strlen(path);
    if (!len || len >= sizeof(addr.sun_path)) return false;
    const int size = (int)(offsetof(struct sockaddr_un, sun_path) + len + 1);
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, path, len + 1);
    SOCKET probe = WSASocketW(AF_UNIX, SOCK_STREAM, 0, NULL, 0, WSA_FLAG_NO_HANDLE_INHERIT);
    if (probe == INVALID_SOCKET) return false;
    u_long nb = 1;
    (void)ioctlsocket(probe, FIONBIO, &nb);
    const int rc = connect(probe, (const struct sockaddr *)&addr, size);
    const int err = (rc == 0) ? 0 : WSAGetLastError();
    const bool active = (rc == 0) || (err == WSAEWOULDBLOCK) || (err == WSAEINPROGRESS);
    closesocket(probe);
    return active;
}

static wchar_t *daemon_windows_env_block(const char *const envp[]) {
    size_t count = 0;
    while (envp[count]) ++count;
    wchar_t **wide_items = calloc(count ? count : 1, sizeof(*wide_items));
    if (!wide_items) return NULL;
    size_t total_chars = 1;
    for (size_t i = 0; i < count; ++i) {
        wide_items[i] = process_widen(envp[i]);
        if (!wide_items[i]) goto fail;
        size_t item_len = wcslen(wide_items[i]) + 1;
        if (item_len > SIZE_MAX / sizeof(wchar_t) - total_chars) goto fail;
        total_chars += item_len;
    }
    if (count == 0) total_chars = 2;
    wchar_t *block = calloc(total_chars, sizeof(wchar_t));
    if (!block) goto fail;
    size_t used = 0;
    for (size_t i = 0; i < count; ++i) {
        size_t item_len = wcslen(wide_items[i]) + 1;
        memcpy(block + used, wide_items[i], item_len * sizeof(wchar_t));
        used += item_len;
        free(wide_items[i]);
    }
    free(wide_items);
    return block;
fail:
    for (size_t i = 0; i < count; ++i) free(wide_items[i]);
    free(wide_items);
    return NULL;
}
#endif

#if !defined(_WIN32)
static bool daemon_ensure_parent_dirs_0700(const char *path) {
    const char *slash = strrchr(path, '/');
    if (!slash || slash == path) return true;
    const size_t parent_len = (size_t)(slash - path);
    char *buf = malloc(parent_len + 1);
    if (!buf) return false;
    memcpy(buf, path, parent_len);
    buf[parent_len] = '\0';
    bool ok = true;
    for (size_t i = 1; i <= parent_len; ++i) {
        if (buf[i] == '/' || buf[i] == '\0') {
            const char saved = buf[i];
            buf[i] = '\0';
            if (mkdir(buf, 0700) != 0 && errno != EEXIST) {
                struct stat st;
                if (stat(buf, &st) != 0 || !S_ISDIR(st.st_mode)) {
                    ok = false;
                    break;
                }
            }
            buf[i] = saved;
        }
    }
    if (ok) (void)chmod(buf, 0700);
    free(buf);
    return ok;
}

static bool daemon_socket_is_active(const char *path) {
    struct sockaddr_un addr = {0};
    const size_t len = strlen(path);
    if (!len || len >= sizeof(addr.sun_path)) return false;
    const socklen_t size = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + len + 1);
    addr.sun_family = AF_UNIX;
#if defined(__APPLE__)
    addr.sun_len = (uint8_t)size;
#endif
    memcpy(addr.sun_path, path, len + 1);
    int probe = socket(AF_UNIX, SOCK_STREAM, 0);
    if (probe < 0) return false;
    (void)fcntl(probe, F_SETFD, FD_CLOEXEC);
    (void)fcntl(probe, F_SETFL, O_NONBLOCK);
    const int rc = connect(probe, (const struct sockaddr *)&addr, size);
    const bool active = (rc == 0) || (errno == EINPROGRESS) || (errno == EAGAIN);
    close(probe);
    return active;
}
#endif

int keel_rt_host_unix_listen(const char *path) {
#if defined(_WIN32)
    if (!path || !*path || !win_ensure_uds_ready()) return -1;
    struct sockaddr_un address;
    memset(&address, 0, sizeof(address));
    const size_t length = strlen(path);
    if (length >= sizeof(address.sun_path)) return -1;
    if (!daemon_ensure_parent_dirs_win(path)) return -1;
    WIN32_FILE_ATTRIBUTE_DATA info;
    if (host_attributes(path, &info)) {
        if (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) return -1;
        if (daemon_socket_is_active_win(path)) return -1;
        wchar_t *wide = host_wide(path);
        if (!wide) return -1;
        const BOOL deleted = DeleteFileW(wide);
        const DWORD err = deleted ? ERROR_SUCCESS : GetLastError();
        free(wide);
        if (!deleted && err != ERROR_FILE_NOT_FOUND) return -1;
    }
    const int size = (int)(offsetof(struct sockaddr_un, sun_path) + length + 1);
    address.sun_family = AF_UNIX;
    memcpy(address.sun_path, path, length + 1);
    const SOCKET fd = WSASocketW(AF_UNIX, SOCK_STREAM, 0, NULL, 0, WSA_FLAG_NO_HANDLE_INHERIT);
    if (fd == INVALID_SOCKET) return -1;
    if (fd > (SOCKET)INT_MAX) {
        closesocket(fd);
        return -1;
    }
    u_long nb = 1;
    if (ioctlsocket(fd, FIONBIO, &nb) != 0) {
        closesocket(fd);
        return -1;
    }
    if (bind(fd, (const struct sockaddr *)&address, size) != 0 || listen(fd, 16) != 0) {
        closesocket(fd);
        wchar_t *wide = host_wide(path);
        if (wide) {
            (void)DeleteFileW(wide);
            free(wide);
        }
        return -1;
    }
    return (int)fd;
#else
    if (!path || !*path) return -1;
    struct sockaddr_un address = {0};
    const size_t length = strlen(path);
    if (length >= sizeof(address.sun_path)) return -1;
    if (!daemon_ensure_parent_dirs_0700(path)) return -1;
    struct stat st;
    if (lstat(path, &st) == 0) {
        if (!S_ISSOCK(st.st_mode)) return -1;
        if (daemon_socket_is_active(path)) return -1;
        if (unlink(path) != 0 && errno != ENOENT) return -1;
    }
    const socklen_t size = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + length + 1);
    address.sun_family = AF_UNIX;
#if defined(__APPLE__)
    address.sun_len = (uint8_t)size;
#endif
    memcpy(address.sun_path, path, length + 1);
#if defined(__linux__)
    const int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
#else
    const int fd = socket(AF_UNIX, SOCK_STREAM, 0);
#endif
    if (fd < 0) return -1;
#if !defined(__linux__)
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) < 0) {
        close(fd);
        return -1;
    }
#endif
#ifdef SO_NOSIGPIPE
    const int enabled = 1;
    (void)setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled));
#endif
    if (bind(fd, (const struct sockaddr *)&address, size) != 0) {
        close(fd);
        return -1;
    }
    if (chmod(path, 0600) != 0 || listen(fd, 16) != 0) {
        close(fd);
        (void)unlink(path);
        return -1;
    }
    return fd;
#endif
}

int keel_rt_host_unix_accept(int listen_fd, int64_t timeout_ms) {
#if defined(_WIN32)
    if (listen_fd < 0 || !win_ensure_uds_ready()) return -1;
    const SOCKET ls = (SOCKET)(uintptr_t)listen_fd;
    int poll_timeout = -1;
    if (timeout_ms >= 0) {
        poll_timeout = timeout_ms > INT_MAX ? INT_MAX : (int)timeout_ms;
    }
    WSAPOLLFD pfd;
    pfd.fd = ls;
    pfd.events = POLLRDNORM;
    pfd.revents = 0;
    const int ready = WSAPoll(&pfd, 1, poll_timeout);
    if (ready == 0) return -2;
    if (ready == SOCKET_ERROR) {
        return WSAGetLastError() == WSAEINTR ? -2 : -1;
    }
    if (!(pfd.revents & POLLRDNORM)) {
        return (pfd.revents & (POLLERR | POLLNVAL)) ? -1 : -2;
    }
    const SOCKET client = accept(ls, NULL, NULL);
    if (client == INVALID_SOCKET) {
        const int err = WSAGetLastError();
        if (err == WSAEWOULDBLOCK || err == WSAEINTR ||
            err == WSAECONNABORTED || err == WSAECONNRESET) {
            return -2;
        }
        return -1;
    }
    if (client > (SOCKET)INT_MAX) {
        closesocket(client);
        return -2;
    }
    (void)SetHandleInformation((HANDLE)client, HANDLE_FLAG_INHERIT, 0);
    u_long nb = 1;
    if (ioctlsocket(client, FIONBIO, &nb) != 0) {
        closesocket(client);
        return -2;
    }
    ULONG peer_pid = 0;
    DWORD bytes_ret = 0;
    if (WSAIoctl(client, SIO_AF_UNIX_GETPEERPID, NULL, 0, &peer_pid, sizeof(peer_pid),
                 &bytes_ret, NULL, NULL) != 0 ||
        bytes_ret != sizeof(peer_pid) || peer_pid == 0 ||
        !win_same_user_pid(peer_pid)) {
        closesocket(client);
        return -2;
    }
    return (int)client;
#else
    if (listen_fd < 0) return -1;
    int poll_timeout = -1;
    if (timeout_ms >= 0) {
        poll_timeout = timeout_ms > INT_MAX ? INT_MAX : (int)timeout_ms;
    }
    struct pollfd pfd = { .fd = listen_fd, .events = POLLIN };
    const int ready = poll(&pfd, 1, poll_timeout);
    if (ready == 0) return -2;
    if (ready < 0) return errno == EINTR ? -2 : -1;
    if (!(pfd.revents & POLLIN)) {
        return (pfd.revents & (POLLERR | POLLNVAL)) ? -1 : -2;
    }
#if defined(__linux__)
    const int client = accept4(listen_fd, NULL, NULL, SOCK_CLOEXEC | SOCK_NONBLOCK);
#else
    const int client = accept(listen_fd, NULL, NULL);
#endif
    if (client < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR ||
            errno == ECONNABORTED || errno == ECONNRESET) {
            return -2;
        }
        return -1;
    }
#if !defined(__linux__)
    if (fcntl(client, F_SETFD, FD_CLOEXEC) < 0 || fcntl(client, F_SETFL, O_NONBLOCK) < 0) {
        close(client);
        return -2;
    }
#endif
#ifdef SO_NOSIGPIPE
    const int enabled = 1;
    (void)setsockopt(client, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled));
#endif
#if defined(__APPLE__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__)
    uid_t peer_uid = (uid_t)-1;
    gid_t peer_gid = (gid_t)-1;
    if (getpeereid(client, &peer_uid, &peer_gid) != 0 || peer_uid != geteuid()) {
        close(client);
        return -2;
    }
#elif defined(__linux__)
    struct ucred cred;
    socklen_t cred_len = sizeof(cred);
    if (getsockopt(client, SOL_SOCKET, SO_PEERCRED, &cred, &cred_len) != 0 ||
        cred_len != sizeof(cred) || cred.uid != geteuid()) {
        close(client);
        return -2;
    }
#endif
    return client;
#endif
}

int64_t keel_rt_host_spawn_daemon(const char *path, uintptr_t argv, uintptr_t envp) {
#if defined(_WIN32)
    if (!path || !*path || !argv) return -1;
    const char *const *c_argv = (const char *const *)argv;
    STARTUPINFOEXW startup;
    memset(&startup, 0, sizeof(startup));
    startup.StartupInfo.cb = sizeof(startup);
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    PROCESS_INFORMATION info;
    SECURITY_ATTRIBUTES inherit = { sizeof(inherit), NULL, TRUE };
    HANDLE nul_in = INVALID_HANDLE_VALUE;
    HANDLE nul_out = INVALID_HANDLE_VALUE;
    SIZE_T attr_size = 0;
    bool attr_ready = false;
    int64_t result_pid = -1;

    wchar_t *program = host_wide(path);
    wchar_t *line = malloc(32767 * sizeof(*line));
    wchar_t *env_block = envp ? daemon_windows_env_block((const char *const *)envp) : NULL;
    if (!program || !line || (envp && !env_block)) goto done;

    line[0] = L'\0';
    size_t used = 0;
    for (size_t i = 0; c_argv[i]; ++i) {
        wchar_t *arg = process_widen(c_argv[i]);
        bool ok = arg && append_windows_arg(line, &used, arg);
        free(arg);
        if (!ok) goto done;
    }

    nul_in = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                         &inherit, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    nul_out = CreateFileW(L"NUL", GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                          &inherit, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (nul_in == INVALID_HANDLE_VALUE || nul_out == INVALID_HANDLE_VALUE) goto done;

    HANDLE handle_list[2] = { nul_in, nul_out };
    InitializeProcThreadAttributeList(NULL, 1, 0, &attr_size);
    startup.lpAttributeList = malloc(attr_size);
    if (!startup.lpAttributeList ||
        !InitializeProcThreadAttributeList(startup.lpAttributeList, 1, 0, &attr_size)) goto done;
    attr_ready = true;
    if (!UpdateProcThreadAttribute(startup.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                   handle_list, sizeof(handle_list), NULL, NULL)) goto done;

    startup.StartupInfo.hStdInput = nul_in;
    startup.StartupInfo.hStdOutput = nul_out;
    startup.StartupInfo.hStdError = nul_out;

    if (CreateProcessW(program, line, NULL, NULL, TRUE,
                       DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP |
                       CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT,
                       env_block, NULL, &startup.StartupInfo, &info)) {
        result_pid = (int64_t)info.dwProcessId;
        CloseHandle(info.hThread);
        CloseHandle(info.hProcess);
    }

done:
    if (attr_ready) DeleteProcThreadAttributeList(startup.lpAttributeList);
    free(startup.lpAttributeList);
    if (nul_in != INVALID_HANDLE_VALUE) CloseHandle(nul_in);
    if (nul_out != INVALID_HANDLE_VALUE) CloseHandle(nul_out);
    free(env_block);
    free(line);
    free(program);
    return result_pid;
#else
    if (!path || !*path || !argv) return -1;
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attrs;
    bool actions_ready = false;
    bool attrs_ready = false;
    int err = posix_spawn_file_actions_init(&actions);
    if (err != 0) return -1;
    actions_ready = true;
    err = posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    if (!err) err = posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
    if (!err) err = posix_spawn_file_actions_adddup2(&actions, STDOUT_FILENO, STDERR_FILENO);
    if (!err) {
        err = posix_spawnattr_init(&attrs);
        if (!err) attrs_ready = true;
    }
    if (!err) {
        sigset_t unblocked, defaults;
        sigemptyset(&unblocked);
        sigemptyset(&defaults);
        sigaddset(&defaults, SIGINT);
        sigaddset(&defaults, SIGTERM);
        sigaddset(&defaults, SIGPIPE);
        short flags = POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF;
#ifdef POSIX_SPAWN_SETSID
        flags |= POSIX_SPAWN_SETSID;
#endif
#if defined(__APPLE__)
        flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif
        err = posix_spawnattr_setsigmask(&attrs, &unblocked);
        if (!err) err = posix_spawnattr_setsigdefault(&attrs, &defaults);
        if (!err) err = posix_spawnattr_setflags(&attrs, flags);
    }
    char *const *use_env = envp ? (char *const *)envp :
#if defined(__APPLE__)
        *_NSGetEnviron();
#else
        environ;
#endif
    pid_t child = -1;
    if (!err) {
        err = posix_spawn(&child, path, &actions, &attrs, (char *const *)argv, use_env);
    }
    if (attrs_ready) posix_spawnattr_destroy(&attrs);
    if (actions_ready) posix_spawn_file_actions_destroy(&actions);
    return err == 0 ? (int64_t)child : -1;
#endif
}

static int g_daemon_capture_fds[2] = { -1, -1 };

#if defined(_WIN32)
static int daemon_open_win_capture_fd(void) {
    wchar_t temp_dir[MAX_PATH + 1];
    DWORD dlen = GetTempPathW(MAX_PATH, temp_dir);
    if (dlen == 0 || dlen > MAX_PATH) {
        memcpy(temp_dir, L".", sizeof(L"."));
    }
    wchar_t temp_path[MAX_PATH + 1];
    if (GetTempFileNameW(temp_dir, L"kdc", 0, temp_path) == 0) return -1;
    HANDLE handle = CreateFileW(temp_path, GENERIC_READ | GENERIC_WRITE,
                                FILE_SHARE_READ | FILE_SHARE_WRITE,
                                NULL, OPEN_EXISTING,
                                FILE_ATTRIBUTE_TEMPORARY | FILE_FLAG_DELETE_ON_CLOSE, NULL);
    if (handle == INVALID_HANDLE_VALUE) {
        (void)DeleteFileW(temp_path);
        return -1;
    }
#ifndef _O_NOINHERIT
#define _O_NOINHERIT 0
#endif
    int fd = _open_osfhandle((intptr_t)handle, _O_RDWR | _O_BINARY | _O_NOINHERIT);
    if (fd < 0) {
        CloseHandle(handle);
        return -1;
    }
    return fd;
}
#else
static int daemon_open_unlinked_capture_fd(void) {
    const char *dir = getenv("TMPDIR");
    if (!dir || !*dir) dir = "/tmp";
    size_t dlen = strlen(dir);
    while (dlen > 1 && dir[dlen - 1] == '/') --dlen;
    char tmpl[PATH_MAX];
    if (dlen + 24 >= sizeof(tmpl)) return -1;
    memcpy(tmpl, dir, dlen);
    memcpy(tmpl + dlen, "/kova-daemon-cap-XXXXXX", 24);
    int fd = mkstemp(tmpl);
    if (fd < 0) return -1;
    (void)unlink(tmpl);
    if (fd < 3) {
        int moved = fcntl(fd, F_DUPFD_CLOEXEC, 3);
        close(fd);
        if (moved < 0) return -1;
        return moved;
    }
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0) {
        close(fd);
        return -1;
    }
    return fd;
}
#endif

int keel_rt_host_stdio_capture_begin(int32_t state[4]) {
    if (!state) return -1;
    state[0] = state[1] = state[2] = state[3] = -1;
#if defined(_WIN32)
    for (int i = 0; i < 2; ++i) {
        if (g_daemon_capture_fds[i] < 0) {
            g_daemon_capture_fds[i] = daemon_open_win_capture_fd();
            if (g_daemon_capture_fds[i] < 0) return -1;
        }
        if (_chsize_s(g_daemon_capture_fds[i], 0) != 0 ||
            _lseeki64(g_daemon_capture_fds[i], 0, SEEK_SET) != 0) {
            _close(g_daemon_capture_fds[i]);
            g_daemon_capture_fds[i] = daemon_open_win_capture_fd();
            if (g_daemon_capture_fds[i] < 0) return -1;
        }
    }
    (void)fflush(NULL);
    const int saved_out = _dup(1);
    const int saved_err = _dup(2);
    if (saved_out < 0 || saved_err < 0) {
        if (saved_out >= 0) _close(saved_out);
        if (saved_err >= 0) _close(saved_err);
        return -1;
    }
    if (_dup2(g_daemon_capture_fds[0], 1) != 0 ||
        _dup2(g_daemon_capture_fds[1], 2) != 0) {
        (void)_dup2(saved_out, 1);
        (void)_dup2(saved_err, 2);
        _close(saved_out);
        _close(saved_err);
        return -1;
    }
    state[0] = saved_out;
    state[1] = saved_err;
    state[2] = g_daemon_capture_fds[0];
    state[3] = g_daemon_capture_fds[1];
    return 0;
#else
    for (int i = 0; i < 2; ++i) {
        if (g_daemon_capture_fds[i] < 0) {
            g_daemon_capture_fds[i] = daemon_open_unlinked_capture_fd();
            if (g_daemon_capture_fds[i] < 0) return -1;
        }
        if (ftruncate(g_daemon_capture_fds[i], 0) != 0 ||
            lseek(g_daemon_capture_fds[i], 0, SEEK_SET) != 0) {
            close(g_daemon_capture_fds[i]);
            g_daemon_capture_fds[i] = daemon_open_unlinked_capture_fd();
            if (g_daemon_capture_fds[i] < 0) return -1;
        }
    }
    (void)fflush(NULL);
    const int saved_out = fcntl(STDOUT_FILENO, F_DUPFD_CLOEXEC, 3);
    const int saved_err = fcntl(STDERR_FILENO, F_DUPFD_CLOEXEC, 3);
    if (saved_out < 0 || saved_err < 0) {
        if (saved_out >= 0) close(saved_out);
        if (saved_err >= 0) close(saved_err);
        return -1;
    }
    if (dup2(g_daemon_capture_fds[0], STDOUT_FILENO) < 0 ||
        dup2(g_daemon_capture_fds[1], STDERR_FILENO) < 0) {
        (void)dup2(saved_out, STDOUT_FILENO);
        (void)dup2(saved_err, STDERR_FILENO);
        close(saved_out);
        close(saved_err);
        return -1;
    }
    state[0] = saved_out;
    state[1] = saved_err;
    state[2] = g_daemon_capture_fds[0];
    state[3] = g_daemon_capture_fds[1];
    return 0;
#endif
}

int keel_rt_host_stdio_capture_end(int32_t state[4], int64_t sizes[2]) {
    if (!state || !sizes) return -1;
    (void)fflush(NULL);
#if defined(_WIN32)
    if (state[0] >= 0) {
        (void)_dup2(state[0], 1);
        _close(state[0]);
        state[0] = -1;
    }
    if (state[1] >= 0) {
        (void)_dup2(state[1], 2);
        _close(state[1]);
        state[1] = -1;
    }
    for (int i = 0; i < 2; ++i) {
        const int fd = state[2 + i];
        if (fd >= 0) {
            const int64_t end_pos = (int64_t)_lseeki64(fd, 0, SEEK_END);
            (void)_lseeki64(fd, 0, SEEK_SET);
            sizes[i] = end_pos >= 0 ? end_pos : 0;
        } else {
            sizes[i] = 0;
        }
    }
    return 0;
#else
    if (state[0] >= 0) {
        (void)dup2(state[0], STDOUT_FILENO);
        close(state[0]);
        state[0] = -1;
    }
    if (state[1] >= 0) {
        (void)dup2(state[1], STDERR_FILENO);
        close(state[1]);
        state[1] = -1;
    }
    for (int i = 0; i < 2; ++i) {
        const int fd = state[2 + i];
        if (fd >= 0) {
            const off_t end_pos = lseek(fd, 0, SEEK_END);
            (void)lseek(fd, 0, SEEK_SET);
            sizes[i] = end_pos >= 0 ? (int64_t)end_pos : 0;
        } else {
            sizes[i] = 0;
        }
    }
    return 0;
#endif
}
