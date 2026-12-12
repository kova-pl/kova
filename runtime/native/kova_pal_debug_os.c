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
#include "kova_pal_debug_os.h"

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
    HANDLE readers[2];
#else
    pid_t child;
    int readers[2];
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


size_t kova_pal_process_size(void) { return sizeof(process_t); }

bool kova_pal_process_start(process_t* process, const char* const argv[], const char* directory) {
    process->readers[0] = process->readers[1] = INVALID_READER;
    return process_start(process, argv, directory);
}

bool kova_pal_process_alive(const process_t* process) { return process->child && !process->exited; }

bool kova_pal_process_status(process_t* process, keel_process_output_t* output) {
    return !kova_pal_process_alive(process) || process_status(process, output);
}

int32_t kova_pal_process_read(process_t* process, int32_t stream, uint8_t* bytes, size_t length) {
    return process->readers[stream] == INVALID_READER ? 0 : read_pipe(process->readers[stream], bytes, length);
}

void kova_pal_process_close_reader(process_t* process, int32_t stream, keel_reactor_t* reactor) {
    if (process->readers[stream] == INVALID_READER) return;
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
    if (process->child) CloseHandle(process->child);
#else
    (void)process;
#endif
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
