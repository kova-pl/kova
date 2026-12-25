#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "kova/runtime/rt_host_os.h"
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_mem.h"

#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <winsock2.h>
#include "rt_windows_utf8.h"
#include <direct.h>
#include <io.h>
#else
#include <pthread.h>
#include <spawn.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <libproc.h>
#include <mach/mach.h>
#include <sys/sysctl.h>
#elif defined(__linux__)
#include <dirent.h>
#include <stdio.h>
#endif
#endif

const char *keel_rt_host_build_directory(void) {
#ifdef KEEL_RT_BUILD_DIRECTORY
    return KEEL_RT_BUILD_DIRECTORY;
#else
    return "";
#endif
}

const char *keel_rt_host_os(void) {
#if defined(_WIN32)
    return "windows";
#elif defined(__APPLE__)
    return "macos";
#else
    return "linux";
#endif
}

const char *keel_rt_host_win_crt(void) {
#if defined(KEEL_WIN_CRT)
    return KEEL_WIN_CRT;
#else
    return "";
#endif
}

const char *keel_rt_host_arch(void) {
#if defined(__aarch64__) || defined(_M_ARM64)
    return "aarch64";
#else
    return "x86_64";
#endif
}

int keel_rt_host_errno(void) { return errno; }
float keel_rt_host_strtof(const char *text) { return strtof(text, NULL); }
double keel_rt_host_strtod(const char *text) { return strtod(text, NULL); }
double keel_rt_host_scalbn(double value, int exponent) { return scalbn(value, exponent); }

#if defined(_WIN32)
/* Keep the original UTF-16 spelling (including any extended path prefix).
 * A module pathname alone can point at a replacement after a rename. */
int keel_rt_host_open_image(void) {
    typedef LONG (NTAPI *same_file_fn)(PVOID, PVOID);
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    FARPROC symbol = ntdll ? GetProcAddress(ntdll, "NtAreMappedFilesTheSame") : NULL;
    same_file_fn same_file;
    memcpy(&same_file, &symbol, sizeof(same_file));
    if (!same_file) return -1;

    wchar_t path[32768];
    DWORD length = GetModuleFileNameW(NULL, path, 32768);
    if (!length || length >= 32768) return -1;
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE,
                              NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) return -1;

    int fd = -1;
    HANDLE mapping = CreateFileMappingW(file, NULL, PAGE_READONLY, 0, 0, NULL);
    if (mapping) {
        void *view = MapViewOfFile(mapping, FILE_MAP_READ, 0, 0, 1);
        if (view) {
            if (same_file(GetModuleHandleW(NULL), view) == 0)
                fd = _open_osfhandle((intptr_t)file, _O_RDONLY | _O_BINARY | _O_NOINHERIT);
            UnmapViewOfFile(view);
        }
        CloseHandle(mapping);
    }
    if (fd < 0) CloseHandle(file);
    return fd;
}

/* Convert the already quoted argv or the environment to the flat Windows
 * representation. Environment entries end with a double NUL. */
static wchar_t *host_windows_vector(const char *const entries[], bool environment) {
    wchar_t *result = NULL;
    size_t length = 0;
    for (size_t i = 0; entries[i]; ++i) {
        const UINT page = environment ? CP_ACP : CP_UTF8;
        const int size = MultiByteToWideChar(page, MB_ERR_INVALID_CHARS, entries[i], -1, NULL, 0);
        if (size <= 0) goto fail;
        wchar_t *grown = realloc(result, (length + (size_t)size + 1) * sizeof(*result));
        if (!grown) goto fail;
        result = grown;
        if (!MultiByteToWideChar(page, MB_ERR_INVALID_CHARS, entries[i], -1, result + length, size))
            goto fail;
        length += (size_t)size;
        if (!environment && entries[i + 1]) result[length - 1] = L' ';
    }
    if (!result) return calloc(2, sizeof(*result));
    result[length] = L'\0';
    return result;
fail:
    free(result);
    return NULL;
}
#endif

#if defined(_WIN32)
typedef struct {
    HANDLE process;
    HANDLE job;
} host_win_child_t;

static HANDLE host_win_create_kill_job(void) {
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

static void host_win_terminate_tree(HANDLE job, HANDLE process) {
    if (job && TerminateJobObject(job, 1)) {
        return;
    }
    if (process) {
        TerminateProcess(process, 1);
    }
}

static void host_win_child_close(host_win_child_t *handle) {
    if (!handle) return;
    if (handle->job) CloseHandle(handle->job);
    if (handle->process) CloseHandle(handle->process);
    free(handle);
}
#else
static void host_posix_kill_process_tree(pid_t pid, int sig) {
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

static void host_reap_pgroup_zombies(pid_t pid) {
    if (pid <= 0) return;
    int status;
    for (;;) {
        pid_t r = waitpid(-pid, &status, WNOHANG);
        if (r > 0) continue;
        if (r < 0 && errno == EINTR) continue;
        break;
    }
}

#if defined(__APPLE__)
static bool host_pgroup_has_other_member(pid_t pid) {
    if (pid <= 0) return false;
    pid_t pids[8];
    int bytes = proc_listpids(PROC_PGRP_ONLY, (uint32_t)pid, pids, (int)sizeof(pids));
    if (bytes <= 0) return false;
    int count = bytes / (int)sizeof(pid_t);
    if (count >= (int)(sizeof(pids) / sizeof(pids[0]))) return true;
    for (int i = 0; i < count; ++i) {
        if (pids[i] > 0 && pids[i] != pid) return true;
    }
    return false;
}
#elif defined(__linux__)
static bool host_pgroup_has_other_member(pid_t pid) {
    if (pid <= 0) return false;
    DIR *proc = opendir("/proc");
    if (!proc) return false;
    bool found = false;
    struct dirent *entry;
    while ((entry = readdir(proc)) != NULL) {
        if (entry->d_name[0] < '0' || entry->d_name[0] > '9') continue;
        char *end = NULL;
        long cand = strtol(entry->d_name, &end, 10);
        if (!end || *end != '\0' || cand <= 0 || (pid_t)cand == pid) continue;
        char stat_path[64];
        snprintf(stat_path, sizeof(stat_path), "/proc/%ld/stat", cand);
        FILE *f = fopen(stat_path, "r");
        if (!f) continue;
        char buf[512];
        size_t n = fread(buf, 1, sizeof(buf) - 1, f);
        fclose(f);
        if (n == 0) continue;
        buf[n] = '\0';
        const char *rparen = strrchr(buf, ')');
        if (!rparen || rparen[1] != ' ') continue;
        char state = '\0';
        long ppid = 0, pgrp = 0;
        if (sscanf(rparen + 2, "%c %ld %ld", &state, &ppid, &pgrp) == 3 &&
            (pid_t)pgrp == pid && state != 'Z' && state != 'X') {
            found = true;
            break;
        }
    }
    closedir(proc);
    return found;
}
#else
static bool host_pgroup_has_other_member(pid_t pid) {
    (void)pid;
    return false;
}
#endif
#endif

intptr_t kova_pal_host_spawn(const char *path, const char *cwd, uintptr_t argv,
                              uintptr_t envp, int32_t mode) {
    const bool quiet = mode == 1;
    const bool background = mode == 2;
#if defined(_WIN32)
    wchar_t *program = host_wide(path);
    wchar_t *directory = cwd ? host_wide(cwd) : NULL;
    wchar_t *line = host_windows_vector((const char *const *)argv, false);
    wchar_t *env = host_windows_vector((const char *const *)envp, true);
    host_win_child_t *handle = calloc(1, sizeof(*handle));
    HANDLE job = (!background && handle) ? host_win_create_kill_job() : NULL;
    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION child;
    startup.cb = sizeof(startup);
    HANDLE sink = INVALID_HANDLE_VALUE;
    if (quiet) {
        SECURITY_ATTRIBUTES inheritable = {sizeof(inheritable), NULL, TRUE};
        sink = CreateFileW(L"NUL", GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                           &inheritable, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
        startup.dwFlags = STARTF_USESTDHANDLES;
        startup.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
        startup.hStdOutput = sink;
        startup.hStdError = sink;
    }
    DWORD creation_flags = CREATE_UNICODE_ENVIRONMENT | (background ? CREATE_NO_WINDOW : 0);
    if (job) creation_flags |= CREATE_SUSPENDED;
    const bool started = handle && (!quiet || sink != INVALID_HANDLE_VALUE) &&
                         program && (!cwd || directory) && line && env &&
                         CreateProcessW(program, line, NULL, NULL, !background,
                                        creation_flags,
                                        env, directory, &startup, &child);
    if (sink != INVALID_HANDLE_VALUE) CloseHandle(sink);
    free(program);
    free(directory);
    free(line);
    free(env);
    if (!started) {
        if (job) CloseHandle(job);
        free(handle);
        return -1;
    }
    if (job) {
        if (!AssignProcessToJobObject(job, child.hProcess)) {
            CloseHandle(job);
            job = NULL;
        }
        if (ResumeThread(child.hThread) == (DWORD)-1) {
            host_win_terminate_tree(job, child.hProcess);
            WaitForSingleObject(child.hProcess, INFINITE);
            CloseHandle(child.hThread);
            CloseHandle(child.hProcess);
            if (job) CloseHandle(job);
            free(handle);
            return -1;
        }
    }
    CloseHandle(child.hThread);
    handle->process = child.hProcess;
    handle->job = job;
    return (intptr_t)handle;
#else
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attrs;
    bool attrs_ready = false;
    if (posix_spawn_file_actions_init(&actions) != 0) return -1;
    int error = 0;
    if (cwd) {
#if defined(__APPLE__)
        // The standardized name requires macOS 26. Keep support for 14+.
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
#endif
        error = posix_spawn_file_actions_addchdir_np(&actions, cwd);
#if defined(__APPLE__)
#pragma clang diagnostic pop
#endif
    }
    if (!error && background)
        error = posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    if (!error && (quiet || background))
        error = posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
    if (!error && (quiet || background))
        error = posix_spawn_file_actions_adddup2(&actions, STDOUT_FILENO, STDERR_FILENO);
    if (!error) {
        error = posix_spawnattr_init(&attrs);
        if (!error) attrs_ready = true;
    }
    if (!error) error = posix_spawnattr_setpgroup(&attrs, 0);
    if (!error) error = posix_spawnattr_setflags(&attrs, POSIX_SPAWN_SETPGROUP);
    pid_t child = -1;
    if (!error)
        error = posix_spawn(&child, path, &actions, &attrs, (char *const *)argv, (char *const *)envp);
    if (attrs_ready) posix_spawnattr_destroy(&attrs);
    posix_spawn_file_actions_destroy(&actions);
    return error ? -1 : child;
#endif
}

int64_t kova_pal_host_wait(intptr_t child) {
#if defined(_WIN32)
    if (child == 0 || child == -1) return -1;
    DWORD status = 0;
    host_win_child_t *handle = (host_win_child_t *)child;
    const bool waited = WaitForSingleObject(handle->process, INFINITE) == WAIT_OBJECT_0 &&
                        GetExitCodeProcess(handle->process, &status);
    host_win_child_close(handle);
    return waited ? (int64_t)status : -1;
#else
    if (child <= 0) return -1;
    int status;
    while (waitpid((pid_t)child, &status, 0) < 0) {
        if (errno != EINTR) return -1;
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    return WIFSIGNALED(status) ? 128 + WTERMSIG(status) : -1;
#endif
}

bool kova_pal_host_reaped(intptr_t child) {
#if defined(_WIN32)
    if (child == 0 || child == -1) return true;
    host_win_child_t *handle = (host_win_child_t *)child;
    if (WaitForSingleObject(handle->process, 0) == WAIT_TIMEOUT) return false;
    host_win_child_close(handle);
    return true;
#else
    if (child <= 0) return true;
    const pid_t pid = (pid_t)child;
    siginfo_t info;
    int wrc;
    do {
        memset(&info, 0, sizeof(info));
        wrc = waitid(P_PID, (id_t)pid, &info, WEXITED | WNOHANG | WNOWAIT);
    } while (wrc < 0 && errno == EINTR);
    if (wrc < 0) return true;
    if (info.si_pid == 0) return false;
    /* Leader exited (still un-reaped zombie, pinning PID/PGID against reuse). */
    if (host_pgroup_has_other_member(pid)) return false;
    int status;
    pid_t rc;
    do { rc = waitpid(pid, &status, WNOHANG); } while (rc < 0 && errno == EINTR);
    host_reap_pgroup_zombies(pid);
    return rc == pid || rc < 0;
#endif
}

void kova_pal_host_stop(intptr_t child, bool force) {
#if defined(_WIN32)
    if (child == 0 || child == -1) return;
    host_win_child_t *handle = (host_win_child_t *)child;
    host_win_terminate_tree(handle->job, handle->process);
    if (force) kova_pal_host_wait(child);
#else
    if (child <= 0) return;
    const pid_t pid = (pid_t)child;
    const int sig = force ? SIGKILL : SIGTERM;
    host_posix_kill_process_tree(pid, sig);
    if (force) {
        kova_pal_host_wait(child);
        host_reap_pgroup_zombies(pid);
    }
#endif
}

#if !defined(_WIN32)
static void *host_reap_child(void *value) {
    const pid_t child = (pid_t)(intptr_t)value;
    while (waitpid(child, NULL, 0) < 0 && errno == EINTR) {}
    return NULL;
}
#endif

void kova_pal_host_reap(intptr_t child) {
#if defined(_WIN32)
    if (child == 0 || child == -1) return;
    host_win_child_close((host_win_child_t *)child);
#else
    if (child <= 0) return;
    pthread_t reaper;
    if (pthread_create(&reaper, NULL, host_reap_child, (void *)child) == 0)
        pthread_detach(reaper);
    else {
        while (waitpid((pid_t)child, NULL, WNOHANG) < 0 && errno == EINTR) {}
    }
#endif
}

uint32_t keel_rt_host_euid(void) {
#if defined(_WIN32)
    return UINT32_MAX;
#else
    return (uint32_t)geteuid();
#endif
}

int keel_rt_host_socket_pair(int32_t fds[2]) {
#if defined(_WIN32)
    (void)fds;
    return -1;
#else
    _Static_assert(sizeof(int32_t) == sizeof(int), "socket descriptor width");
    return socketpair(AF_UNIX, SOCK_STREAM, 0, fds);
#endif
}

int keel_rt_host_close(int fd) {
#if defined(_WIN32)
    return _close(fd);
#else
    return close(fd);
#endif
}

int keel_rt_host_audit_open(int directory, const char *name) {
#if defined(_WIN32)
    (void)directory;
    (void)name;
    return -1;
#else
    return openat(directory, name,
                  O_RDWR | O_CREAT | O_APPEND | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW, 0600);
#endif
}

uint32_t kova_pal_host_platform(void) {
#if defined(_WIN32)
    return 1;
#elif defined(__linux__)
    return 2;
#else
    return 0;
#endif
}

int64_t keel_rt_host_cpu_count(void) {
#if defined(_WIN32)
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    return info.dwNumberOfProcessors > 0 ? (int64_t)info.dwNumberOfProcessors : -1;
#elif defined(_SC_NPROCESSORS_ONLN)
    const long n = sysconf(_SC_NPROCESSORS_ONLN);
    return n > 0 ? (int64_t)n : -1;
#else
    return -1;
#endif
}

int64_t kova_pal_host_total_memory_bytes(void) {
#if defined(_WIN32)
    MEMORYSTATUSEX st;
    st.dwLength = sizeof(st);
    if (!GlobalMemoryStatusEx(&st)) return -1;
    return st.ullTotalPhys <= (uint64_t)INT64_MAX ? (int64_t)st.ullTotalPhys : INT64_MAX;
#elif defined(__APPLE__)
    uint64_t mem = 0;
    size_t len = sizeof(mem);
    if (sysctlbyname("hw.memsize", &mem, &len, NULL, 0) != 0 || mem == 0) return -1;
    return mem <= (uint64_t)INT64_MAX ? (int64_t)mem : INT64_MAX;
#else
    return -1;
#endif
}

int64_t kova_pal_host_avail_memory_bytes(void) {
#if defined(_WIN32)
    MEMORYSTATUSEX st;
    st.dwLength = sizeof(st);
    if (!GlobalMemoryStatusEx(&st)) return -1;
    return st.ullAvailPhys <= (uint64_t)INT64_MAX ? (int64_t)st.ullAvailPhys : INT64_MAX;
#elif defined(__APPLE__)
    vm_size_t page_size = 0;
    if (host_page_size(mach_host_self(), &page_size) != KERN_SUCCESS || page_size == 0) return -1;
    vm_statistics64_data_t vm_stat;
    mach_msg_type_number_t count = HOST_VM_INFO64_COUNT;
    if (host_statistics64(mach_host_self(), HOST_VM_INFO64,
                          (host_info64_t)&vm_stat, &count) != KERN_SUCCESS) return -1;
    const uint64_t pages = (uint64_t)vm_stat.free_count + (uint64_t)vm_stat.inactive_count;
    const uint64_t bytes = pages * (uint64_t)page_size;
    return bytes <= (uint64_t)INT64_MAX ? (int64_t)bytes : INT64_MAX;
#else
    return -1;
#endif
}

/* Process ABI used by the compiler and std.os. */
extern int64_t keel_argc(void);
extern const char* keel_argv(int64_t idx);

int64_t keel_os_args_count(void) { return keel_argc(); }

const char* keel_os_arg(int64_t index) { return keel_argv(index); }

const char* keel_os_cwd(void) {
#if defined(_WIN32)
    char* cwd = _getcwd(NULL, 0);
#else
    char* cwd = getcwd(NULL, 0);
#endif
    if (!cwd) return "";
    size_t len = strlen(cwd);
    char* out = keel_rt_alloc_cstr(len);
    if (out) memcpy(out, cwd, len + 1);
    free(cwd);
    return out ? out : "";
}

int64_t keel_os_pid(void) {
#if defined(_WIN32)
    return (int64_t)GetCurrentProcessId();
#else
    return (int64_t)getpid();
#endif
}

void keel_os_exit(int64_t code) {
    keel_rt_domain_shutdown();
    exit((int)code);
}

#if !defined(_WIN32)
int64_t keel_rt_wall_timespec_to_ns(struct timespec ts) {
    const uint64_t ns_per_sec = UINT64_C(1000000000);
    const uint64_t max_ns = (uint64_t)INT64_MAX;
    if (ts.tv_sec < 0) return 0;
    const uint64_t sec = (uint64_t)ts.tv_sec;
    if (ts.tv_nsec < 0) {
        const uint64_t neg_nsec = (uint64_t)0 - (uint64_t)ts.tv_nsec;
        const uint64_t borrow_sec = (neg_nsec + ns_per_sec - 1) / ns_per_sec;
        if (borrow_sec > sec) return 0;
        const uint64_t adj_sec = sec - borrow_sec;
        const uint64_t adj_nsec = borrow_sec * ns_per_sec - neg_nsec;
        if (adj_sec > (max_ns - adj_nsec) / ns_per_sec) return INT64_MAX;
        return (int64_t)(adj_sec * ns_per_sec + adj_nsec);
    }
    const uint64_t nsec = (uint64_t)ts.tv_nsec;
    if (nsec >= max_ns) return INT64_MAX;
    if (sec > (max_ns - nsec) / ns_per_sec) return INT64_MAX;
    return (int64_t)(sec * ns_per_sec + nsec);
}
#endif

int64_t keel_wall_now_ns(void) {
#if defined(_WIN32)
    FILETIME file_time;
    GetSystemTimeAsFileTime(&file_time);
    uint64_t ticks = ((uint64_t)file_time.dwHighDateTime << 32) | file_time.dwLowDateTime;
    const uint64_t unix_epoch_100ns = UINT64_C(116444736000000000);
    if (ticks < unix_epoch_100ns) return 0;
    uint64_t ns = (ticks - unix_epoch_100ns) * UINT64_C(100);
    return ns > (uint64_t)INT64_MAX ? INT64_MAX : (int64_t)ns;
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) return 0;
    return keel_rt_wall_timespec_to_ns(ts);
#endif
}

void keel_rt_set_env(const char* name, const char* value) {
    if (!name) return;
    keel_rt_host_setenv(name, value ? value : "");
}
