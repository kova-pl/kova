#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "keel/runtime/rt_host_os.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#if defined(_WIN32)
#include <winsock2.h>
#include "rt_windows_utf8.h"
#include <direct.h>
#include <io.h>
#include <wchar.h>
#else
#include <dirent.h>
#include <poll.h>
#include <pthread.h>
#include <stddef.h>
#include <spawn.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <crt_externs.h>
#include <libproc.h>
#include <mach/mach.h>
#include <mach-o/dyld.h>
#include <sys/sysctl.h>
#else
extern char **environ;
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

#ifndef KEEL_WIN_CRT
#define KEEL_WIN_CRT ""
#endif
const char *keel_rt_host_win_crt(void) { return KEEL_WIN_CRT; }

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

#if !defined(_WIN32)
static const char *host_copy_text(const char *text, size_t length) {
    char *copy = keel_rt_alloc_cstr(length);
    if (!copy) return NULL;
    memcpy(copy, text, length);
    copy[length] = '\0';
    return copy;
}

#else
static char *host_utf8(const wchar_t *wide) {
    const int size = host_utf8_size(wide);
    if (!size) return NULL;
    char *text = keel_rt_alloc_cstr((size_t)size - 1);
    if (!text || !host_utf8_write(wide, text, size)) return NULL;
    return text;
}

static const char *host_windows_path(wchar_t *wide, DWORD length, DWORD capacity) {
    if (!length || length >= capacity) return "";
    if (wcsncmp(wide, L"\\\\?\\UNC\\", 8) == 0) {
        wide += 6;
        wide[0] = L'\\';
    } else if (wcsncmp(wide, L"\\\\?\\", 4) == 0) {
        wide += 4;
    }
    for (wchar_t *ch = wide; *ch; ++ch) {
        if (*ch == L'\\') *ch = L'/';
    }
    const char *text = host_utf8(wide);
    return text ? text : "";
}

static const char *host_handle_path(HANDLE file) {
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
static const char *host_readlink(const char *path) {
    char data[PATH_MAX];
    const ssize_t size = readlink(path, data, sizeof(data));
    if (size <= 0 || (size_t)size == sizeof(data)) return "";
    const char *text = host_copy_text(data, (size_t)size);
    return text ? text : "";
}
#endif

const char *keel_rt_host_executable(void) {
#if defined(_WIN32)
    wchar_t path[32768];
    const DWORD size = GetModuleFileNameW(NULL, path, 32768);
    return host_windows_path(path, size, 32768);
#elif defined(__APPLE__)
    char path[PATH_MAX];
    uint32_t size = sizeof(path);
    if (_NSGetExecutablePath(path, &size) != 0) return "";
    const char *text = host_copy_text(path, strlen(path));
    return text ? text : "";
#else
    return host_readlink("/proc/self/exe");
#endif
}

const char *keel_rt_host_stdout_path(void) {
#if defined(_WIN32)
    return host_handle_path(GetStdHandle(STD_OUTPUT_HANDLE));
#elif defined(__APPLE__)
    struct vnode_fdinfowithpath info;
    if (proc_pidfdinfo(getpid(), STDOUT_FILENO, PROC_PIDFDVNODEPATHINFO,
                       &info, (int)sizeof(info)) != (int)sizeof(info)) return "";
    const char *path = info.pvip.vip_path;
    const char *text = host_copy_text(path, strnlen(path, sizeof(info.pvip.vip_path)));
    return text ? text : "";
#else
    return host_readlink("/proc/self/fd/1");
#endif
}

const char *keel_rt_host_realpath(const char *path) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return "";
    const HANDLE file = CreateFileW(wide, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                    NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    free(wide);
    if (file == INVALID_HANDLE_VALUE) return "";
    const char *result = host_handle_path(file);
    CloseHandle(file);
    return result;
#else
    char *resolved = realpath(path, NULL);
    if (!resolved) return "";
    const char *result = host_copy_text(resolved, strlen(resolved));
    free(resolved);
    return result ? result : "";
#endif
}

const char *keel_rt_host_resolve_leaf(const char *path, int32_t *is_link) {
    *is_link = 0;
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return "";
    const HANDLE file = CreateFileW(wide, FILE_READ_ATTRIBUTES,
                                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                    NULL, OPEN_EXISTING,
                                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    free(wide);
    if (file == INVALID_HANDLE_VALUE) return "";
    FILE_ATTRIBUTE_TAG_INFO info;
    const char *result = "";
    if (GetFileInformationByHandleEx(file, FileAttributeTagInfo, &info, sizeof(info))) {
        *is_link = (info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
        if (!*is_link) result = host_handle_path(file);
    }
    CloseHandle(file);
    return result;
#else
    struct stat info;
    if (lstat(path, &info) != 0) return "";
    *is_link = S_ISLNK(info.st_mode) != 0;
    if (*is_link) return "";
    const char *result = host_copy_text(path, strlen(path));
    return result ? result : "";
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

int32_t keel_rt_host_frozen_read(const char *path, int64_t limit,
                                 int64_t map_threshold, int64_t view[2]) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return -1;
    FILE *file = _wfopen(wide, L"rb");
    free(wide);
    if (!file) return -1;
    struct _stat64 info;
    int stat_ok = _fstat64(_fileno(file), &info) == 0 &&
                  (info.st_mode & _S_IFMT) == _S_IFREG;
    /* A private buffer lets the publisher replace the file while a view is live. */
    (void)map_threshold;
#else
    FILE *file = fopen(path, "rb");
    if (!file) return -1;
    const int fd = fileno(file);
    struct stat info;
    int stat_ok = fstat(fd, &info) == 0 && S_ISREG(info.st_mode);
#endif
    int32_t result = -2;
    if (!stat_ok || info.st_size < 0) goto done;
    if (info.st_size > limit || (uint64_t)info.st_size > SIZE_MAX) {
        result = -4;
        goto done;
    }
    const size_t size = (size_t)info.st_size;
    void *data = NULL;
#if !defined(_WIN32)
    if (size != 0 && info.st_size >= map_threshold) {
        data = mmap(NULL, size, PROT_READ, MAP_PRIVATE, fd, 0);
        if (data == MAP_FAILED) goto done;
        result = 1;
        goto success;
    }
#endif
    if (size != 0) {
        data = malloc(size);
        if (!data) {
            result = -3;
            goto done;
        }
        if (fread(data, 1, size, file) != size) {
            free(data);
            goto done;
        }
    }
    result = 0;
#if !defined(_WIN32)
success:
#endif
    view[0] = (int64_t)(intptr_t)data;
    view[1] = info.st_size;
done:
    fclose(file);
    return result;
}

void keel_rt_host_frozen_release(int64_t address, int64_t size, int32_t mapped) {
    void *data = (void *)(intptr_t)address;
#if defined(_WIN32)
    (void)size;
    (void)mapped;
#else
    if (mapped) {
        munmap(data, (size_t)size);
        return;
    }
#endif
    free(data);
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

int keel_rt_host_copy_executable(const char *source, const char *destination) {
#if defined(_WIN32)
    (void)source;
    (void)destination;
    return 0;
#else
    return access(source, X_OK) == 0 ? chmod(destination, 0755) : 0;
#endif
}

int keel_rt_host_seal_file(const char *path) {
#if defined(_WIN32)
    wchar_t *wide = host_wide(path);
    if (!wide) return -1;
    const DWORD attrs = GetFileAttributesW(wide);
    const bool ok = attrs != INVALID_FILE_ATTRIBUTES &&
                    SetFileAttributesW(wide, attrs | FILE_ATTRIBUTE_READONLY);
    free(wide);
    return ok ? 0 : -1;
#else
    struct stat info;
    if (stat(path, &info) != 0) return -1;
    return chmod(path, info.st_mode & ~(S_IWUSR | S_IWGRP | S_IWOTH));
#endif
}

int keel_rt_host_seal_cache_file(const char *path) {
#if defined(_WIN32)
    return keel_rt_host_seal_file(path);
#else
    return chmod(path, 0444);
#endif
}

int keel_rt_host_copy_file_mode(const char *source, const char *destination) {
#if defined(_WIN32)
    return keel_rt_host_copy_executable(source, destination);
#else
    struct stat info;
    if (stat(source, &info) != 0) return -1;
    return chmod(destination, info.st_mode & 0777);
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

const char *keel_rt_host_dir_next(int64_t directory, int64_t *kind_out) {
    host_dir_t *dir = (host_dir_t *)(intptr_t)directory;
#if defined(_WIN32)
    if (dir->search == INVALID_HANDLE_VALUE) {
        *kind_out = 0;
        return "";
    }
    if (!dir->first && !FindNextFileW(dir->search, &dir->entry)) {
        *kind_out = GetLastError() == ERROR_NO_MORE_FILES ? 0 : -1;
        return "";
    }
    dir->first = false;
    const DWORD attrs = dir->entry.dwFileAttributes;
    const int kind = (attrs & FILE_ATTRIBUTE_REPARSE_POINT) ? KEEL_HOST_ENTRY_LINK
                   : (attrs & FILE_ATTRIBUTE_DIRECTORY) ? KEEL_HOST_ENTRY_DIR
                   : KEEL_HOST_ENTRY_FILE;
    const char *name = host_utf8(dir->entry.cFileName);
#else
    errno = 0;
    const struct dirent *entry = readdir(dir);
    if (!entry) {
        *kind_out = errno ? -1 : 0;
        return "";
    }
    const int kind = entry->d_type == DT_LNK ? KEEL_HOST_ENTRY_LINK
                   : entry->d_type == DT_DIR ? KEEL_HOST_ENTRY_DIR
                   : entry->d_type == DT_REG ? KEEL_HOST_ENTRY_FILE
                   : entry->d_type == DT_UNKNOWN ? KEEL_HOST_ENTRY_UNKNOWN
                   : KEEL_HOST_ENTRY_OTHER;
    const char *name = host_copy_text(entry->d_name, strlen(entry->d_name));
#endif
    *kind_out = name ? kind : -1;
    return name ? name : "";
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

#if defined(_WIN32)
static int host_windows_setenv(const char *key, const char *value) {
    if (!key || !*key || strchr(key, '=')) return EINVAL;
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

int keel_rt_host_setenv(const char *key, const char *value) {
#if defined(_WIN32)
    return value ? host_windows_setenv(key, value) : EINVAL;
#else
    return setenv(key, value, 1);
#endif
}

int keel_rt_host_unsetenv(const char *key) {
#if defined(_WIN32)
    return host_windows_setenv(key, NULL);
#else
    return unsetenv(key);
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

#if defined(_WIN32)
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

static int64_t host_spawn_wait(const char *path, const char *cwd, uintptr_t argv,
                               uintptr_t envp, bool quiet) {
    if (fflush(NULL) != 0) return -1;
#if defined(_WIN32)
    wchar_t *program = host_wide(path);
    wchar_t *directory = *cwd ? host_wide(cwd) : NULL;
    wchar_t *line = host_windows_vector((const char *const *)argv, false);
    wchar_t *env = host_windows_vector((const char *const *)envp, true);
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
    const bool started = (!quiet || sink != INVALID_HANDLE_VALUE) &&
                         program && (!*cwd || directory) && line && env &&
                         CreateProcessW(program, line, NULL, NULL, TRUE,
                                        CREATE_UNICODE_ENVIRONMENT, env, directory, &startup, &child);
    if (sink != INVALID_HANDLE_VALUE) CloseHandle(sink);
    free(program);
    free(directory);
    free(line);
    free(env);
    if (!started) return -1;
    CloseHandle(child.hThread);
    DWORD status;
    const bool waited = WaitForSingleObject(child.hProcess, INFINITE) == WAIT_OBJECT_0 &&
                        GetExitCodeProcess(child.hProcess, &status);
    CloseHandle(child.hProcess);
    return waited ? (int64_t)status : -1;
#else
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions) != 0) return -1;
    int error = 0;
    if (*cwd) {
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
    if (!error && quiet)
        error = posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
    if (!error && quiet)
        error = posix_spawn_file_actions_adddup2(&actions, STDOUT_FILENO, STDERR_FILENO);
    pid_t child;
    if (!error)
        error = posix_spawn(&child, path, &actions, NULL, (char *const *)argv, (char *const *)envp);
    posix_spawn_file_actions_destroy(&actions);
    if (error) return -1;
    int status;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) return -1;
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    return WIFSIGNALED(status) ? 128 + WTERMSIG(status) : -1;
#endif
}

int64_t keel_rt_host_spawn(const char *path, const char *cwd, uintptr_t argv, uintptr_t envp) {
    return host_spawn_wait(path, cwd, argv, envp, false);
}

int64_t keel_rt_host_spawn_quiet(const char *path, const char *cwd, uintptr_t argv, uintptr_t envp) {
    return host_spawn_wait(path, cwd, argv, envp, true);
}

#if !defined(_WIN32)
static void *host_reap_child(void *value) {
    const pid_t child = (pid_t)(intptr_t)value;
    while (waitpid(child, NULL, 0) < 0 && errno == EINTR) {}
    return NULL;
}
#endif

int64_t keel_rt_host_spawn_background(const char *path, uintptr_t argv, uintptr_t envp) {
#if defined(_WIN32)
    wchar_t *program = host_wide(path);
    wchar_t *line = host_windows_vector((const char *const *)argv, false);
    wchar_t *env = host_windows_vector((const char *const *)envp, true);
    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION child;
    startup.cb = sizeof(startup);
    const bool started = program && line && env &&
        CreateProcessW(program, line, NULL, NULL, FALSE, CREATE_UNICODE_ENVIRONMENT |
                       CREATE_NO_WINDOW, env, NULL, &startup, &child);
    free(program);
    free(line);
    free(env);
    if (!started) return -1;
    CloseHandle(child.hThread);
    CloseHandle(child.hProcess);
#else
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions) != 0) return -1;
    int error = posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    for (int fd = STDOUT_FILENO; !error && fd <= STDERR_FILENO; ++fd)
        error = posix_spawn_file_actions_addopen(&actions, fd, "/dev/null", O_WRONLY, 0);
    pid_t child;
    if (!error) error = posix_spawn(&child, path, &actions, NULL, (char *const *)argv, (char *const *)envp);
    posix_spawn_file_actions_destroy(&actions);
    if (error) return -1;
    pthread_t reaper;
    if (pthread_create(&reaper, NULL, host_reap_child, (void *)(intptr_t)child) == 0)
        pthread_detach(reaper);
    else
        waitpid(child, NULL, WNOHANG);
#endif
    return 0;
}

int64_t keel_rt_host_read(int fd, void *bytes, int64_t count) {
    if (count < 0 || count > INT_MAX) return -1;
#if defined(_WIN32)
    return _read(fd, bytes, (unsigned int)count);
#else
    ssize_t got;
    do { got = read(fd, bytes, (size_t)count); } while (got < 0 && errno == EINTR);
    return got;
#endif
}

int64_t keel_rt_host_write(int fd, const char *text, int64_t count) {
    if (count < 0 || count > INT_MAX) return -1;
#if defined(_WIN32)
    return _write(fd, text, (unsigned int)count);
#else
    ssize_t wrote;
    do { wrote = write(fd, text, (size_t)count); } while (wrote < 0 && errno == EINTR);
    return wrote;
#endif
}

void keel_rt_host_binary_stdio(void) {
#if defined(_WIN32)
    _setmode(0, _O_BINARY);
    _setmode(1, _O_BINARY);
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

uint32_t keel_rt_host_euid(void) {
#if defined(_WIN32)
    return UINT32_MAX;
#else
    return (uint32_t)geteuid();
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

#if !defined(_WIN32)
static bool host_socket_wait(int fd, short events, uint64_t deadline) {
    struct pollfd ready = { .fd = fd, .events = events };
    for (;;) {
        struct timespec time;
        if (clock_gettime(CLOCK_MONOTONIC, &time) != 0) return false;
        const uint64_t now = (uint64_t)time.tv_sec * 1000000000 + (uint64_t)time.tv_nsec;
        if (now >= deadline) return false;
        const uint64_t remaining = deadline - now;
        const uint64_t ms = remaining / 1000000 + (remaining % 1000000 != 0);
        const int status = poll(&ready, 1, ms > INT_MAX ? INT_MAX : (int)ms);
        if (status > 0) return (ready.revents & (events | POLLHUP)) != 0;
        if (status == 0 || errno != EINTR) return false;
    }
}
#endif

int keel_rt_host_unix_connect(const char *path, uint64_t deadline) {
#if defined(_WIN32)
    (void)path;
    (void)deadline;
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
    if (connect(fd, (const struct sockaddr *)&address, size) == 0) return fd;
    if (errno == EINPROGRESS && host_socket_wait(fd, POLLOUT, deadline)) {
        int error = 0;
        socklen_t error_size = sizeof(error);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &error_size) == 0 && error == 0)
            return fd;
    }
#if !defined(__linux__) || defined(SO_NOSIGPIPE)
fail:
#endif
    close(fd);
    return -1;
#endif
}

int keel_rt_host_unix_transfer(int fd, void *data, int64_t length, int writing, uint64_t deadline) {
#if defined(_WIN32)
    (void)fd;
    (void)data;
    (void)length;
    (void)writing;
    (void)deadline;
    return -1;
#else
#ifdef MSG_NOSIGNAL
    const int send_flags = MSG_NOSIGNAL;
#else
    const int send_flags = 0;
#endif
    if (length < 0 || length > INT_MAX) return -1;
    unsigned char *bytes = data;
    size_t remaining = (size_t)length;
    while (remaining) {
        if (!host_socket_wait(fd, writing ? POLLOUT : POLLIN, deadline)) return -1;
        const ssize_t count = writing ? send(fd, bytes, remaining, send_flags)
                                      : recv(fd, bytes, remaining, 0);
        if (count > 0) {
            bytes += count;
            remaining -= (size_t)count;
        } else if (count == 0 || (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK)) {
            return -1;
        }
    }
    return 0;
#endif
}

int keel_rt_host_socket_pair(int32_t fds[2]) {
#if defined(_WIN32)
    (void)fds;
    return -1;
#else
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair) != 0) return -1;
    fds[0] = pair[0];
    fds[1] = pair[1];
    return 0;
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

int keel_rt_host_audit_write(const char *path, const char *record, int64_t length) {
    if (length <= 0 || length > INT_MAX) return -1;
#if defined(_WIN32)
    if (length > 65536) return -1;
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
#else
    const int fd = openat(AT_FDCWD, path,
                          O_WRONLY | O_APPEND | O_CREAT | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return -1;
    struct stat info;
    const bool written = fstat(fd, &info) == 0 && S_ISREG(info.st_mode) &&
                         keel_rt_host_write(fd, record, length) == length && fsync(fd) == 0;
    const bool closed = close(fd) == 0;
#endif
    return written && closed ? 0 : -1;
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

#if defined(__linux__)
static int64_t host_proc_meminfo_kb(const char *field) {
    FILE *fp = fopen("/proc/meminfo", "rb");
    if (!fp) return -1;
    char line[256];
    const size_t flen = strlen(field);
    int64_t result = -1;
    while (fgets(line, (int)sizeof(line), fp)) {
        if (strncmp(line, field, flen) == 0 && line[flen] == ':') {
            const char *p = line + flen + 1;
            while (*p == ' ' || *p == '\t') ++p;
            char *end = NULL;
            long long val = strtoll(p, &end, 10);
            if (end != p && val >= 0) {
                result = (int64_t)val * 1024;
            }
            break;
        }
    }
    fclose(fp);
    return result;
}
#endif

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

int64_t keel_rt_host_total_memory_bytes(void) {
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
#elif defined(__linux__)
    return host_proc_meminfo_kb("MemTotal");
#else
    return -1;
#endif
}

int64_t keel_rt_host_avail_memory_bytes(void) {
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
#elif defined(__linux__)
    int64_t avail = host_proc_meminfo_kb("MemAvailable");
    if (avail >= 0) return avail;
    return host_proc_meminfo_kb("MemFree");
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
    if (ts.tv_sec < 0 || ts.tv_sec > (time_t)(INT64_MAX / 1000000000)) return INT64_MAX;
    return (int64_t)ts.tv_sec * INT64_C(1000000000) + (int64_t)ts.tv_nsec;
#endif
}

void keel_rt_set_env(const char* name, const char* value) {
    if (!name) return;
    keel_rt_host_setenv(name, value ? value : "");
}
