#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "keel/shim/host_shim.h"
#include "keel/shim/link_timings.h"

#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0600
#endif
#include <windows.h>
#include <direct.h>
#include <io.h>
#include <wchar.h>
#else
#include <dirent.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <sys/param.h>
#endif
#endif

#if defined(_MSC_VER)
#define KEEL_HOST_TLS __declspec(thread)
#else
#define KEEL_HOST_TLS _Thread_local
#endif

const char* keel_host_executable_suffix(void) {
#if defined(_WIN32)
    return ".exe";
#else
    return "";
#endif
}

const char* keel_host_os(void) {
#if defined(_WIN32)
    return "windows";
#elif defined(__APPLE__)
    return "macos";
#else
    return "linux";
#endif
}

const char* keel_host_arch(void) {
#if defined(__aarch64__) || defined(_M_ARM64)
    return "aarch64";
#else
    return "x86_64";
#endif
}

const char* keel_host_configured_source_root(void) { return KEEL_SOURCE_ROOT; }

const char* keel_host_configured_runtime_dir(void) { return KEEL_RT_BUILD_DIR; }

const char* keel_host_configured_macos_sdk(void) {
#ifdef KEEL_MACOS_SDK_PATH
    return KEEL_MACOS_SDK_PATH;
#else
    return "";
#endif
}

int64_t keel_host_uses_debug_crt(void) {
#if defined(KEEL_WIN_CRT_DEBUG) && KEEL_WIN_CRT_DEBUG
    return 1;
#else
    return 0;
#endif
}

static KEEL_HOST_TLS keel_link_timings_t last_link_timings;
static KEEL_HOST_TLS int kir_materialization_requested;

keel_link_timings_t* keel_host_last_link_timings(void) { return &last_link_timings; }

void keel_backend_require_kir_materialization(void) { kir_materialization_requested = 1; }

int keel_host_take_kir_materialization_request(void) {
    const int requested = kir_materialization_requested;
    kir_materialization_requested = 0;
    return requested;
}

int64_t keel_backend_last_timing_us(int64_t which) {
    switch (which) {
        case 0: return last_link_timings.kir_deserialize_us;
        case 1: return last_link_timings.llvm_lower_us;
        case 2: return last_link_timings.llvm_codegen_us;
        case 3: return last_link_timings.lld_link_us;
        case 4: return last_link_timings.cgu_total;
        case 5: return last_link_timings.cgu_hits;
        case 6: return last_link_timings.cgu_misses;
        case 7: return last_link_timings.kir_materialization_skipped;
        case 8: return last_link_timings.cache_stat_count;
        case 9: return last_link_timings.cache_sequential_bytes;
        default: return 0;
    }
}

static KEEL_HOST_TLS int64_t stage1_pointer_width = 64;

int64_t keel_host_pointer_width(void) { return stage1_pointer_width; }

int64_t keel_host_set_pointer_width(int64_t width) {
    int64_t previous = stage1_pointer_width;
    stage1_pointer_width = width;
    return previous;
}

static KEEL_HOST_TLS const char* cli_io_profile;
static KEEL_HOST_TLS uint64_t cli_io_profile_generation;

const char* keel_host_cli_io_profile(uint64_t* generation) {
    if (generation) *generation = cli_io_profile_generation;
    return cli_io_profile ? cli_io_profile : "";
}

int64_t keel_host_set_io_profile(const char* profile) {
    static const char* const valid[] = {
        "auto", "local-nvme", "network-low-io", "overlay-sandbox", "hdd",
    };
    if (!profile) return 1;
    for (size_t i = 0; i < sizeof(valid) / sizeof(*valid); ++i) {
        if (strcmp(profile, valid[i]) == 0) {
            cli_io_profile = valid[i];
            ++cli_io_profile_generation;
            return 0;
        }
    }
    return 1;
}

static const char* overlay_find(int64_t handle, const char* path) {
    if (!handle || !path || !*path) return NULL;
    const keel_host_overlay_t* overlay = (const keel_host_overlay_t*)(uintptr_t)handle;
    return overlay->find(overlay->context, path);
}

int64_t keel_host_overlay_has(int64_t handle, const char* path) {
    return overlay_find(handle, path) != NULL;
}

const char* keel_host_overlay_read(int64_t handle, const char* path) {
    const char* text = overlay_find(handle, path);
    return text ? text : "";
}

static KEEL_HOST_TLS char host_error[512];

static void set_error_detail(const char* context, const char* detail) {
    if (detail && *detail) {
        snprintf(host_error, sizeof(host_error), "%s: %s", context, detail);
    } else {
        snprintf(host_error, sizeof(host_error), "%s", context);
    }
}

#if defined(_WIN32)
static int ascii_letter(int c) {
    return (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z');
}

static void set_windows_error_code(const char* context, DWORD code) {
    wchar_t wide[256];
    char utf8[768];
    DWORD length = FormatMessageW(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS,
                                  NULL, code, 0, wide, (DWORD)(sizeof(wide) / sizeof(*wide)), NULL);
    while (length > 0 && (wide[length - 1] == L'\r' || wide[length - 1] == L'\n')) --length;
    int bytes = length
                    ? WideCharToMultiByte(CP_UTF8, 0, wide, (int)length, utf8, sizeof(utf8) - 1,
                                          NULL, NULL)
                    : 0;
    utf8[bytes > 0 ? bytes : 0] = '\0';
    if (bytes > 0) {
        set_error_detail(context, utf8);
    } else {
        char fallback[64];
        snprintf(fallback, sizeof(fallback), "Windows error %lu", (unsigned long)code);
        set_error_detail(context, fallback);
    }
}

static void set_windows_error(const char* context) {
    set_windows_error_code(context, GetLastError());
}

static wchar_t* widen_utf8(const char* text, const char* context) {
    if (!text) return NULL;
    int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, -1, NULL, 0);
    if (length < 1) {
        set_error_detail(context, "invalid UTF-8");
        return NULL;
    }
    wchar_t* wide = malloc((size_t)length * sizeof(*wide));
    if (!wide) {
        set_error_detail(context, "out of memory");
        return NULL;
    }
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, -1, wide, length) != length) {
        free(wide);
        set_error_detail(context, "invalid UTF-8");
        return NULL;
    }
    return wide;
}

static char* narrow_utf8(const wchar_t* text, const char* context) {
    int length = WideCharToMultiByte(CP_UTF8, 0, text, -1, NULL, 0, NULL, NULL);
    if (length < 1) {
        set_error_detail(context, "cannot convert Windows text to UTF-8");
        return NULL;
    }
    char* utf8 = malloc((size_t)length);
    if (!utf8) {
        set_error_detail(context, "out of memory");
        return NULL;
    }
    if (WideCharToMultiByte(CP_UTF8, 0, text, -1, utf8, length, NULL, NULL) != length) {
        free(utf8);
        set_error_detail(context, "cannot convert Windows text to UTF-8");
        return NULL;
    }
    return utf8;
}
#else
static void set_errno_code(const char* context, int code) {
    char detail[256];
    snprintf(detail, sizeof(detail), "%s", strerror(code));
    set_error_detail(context, detail);
}

static void set_errno_error(const char* context) {
    set_errno_code(context, errno);
}
#endif

void keel_host_last_error(char* buf, size_t cap) {
    if (!buf || cap == 0) return;
    snprintf(buf, cap, "%s", host_error);
}

static int64_t copy_string_out(const char* value, char* buf, uint64_t cap, uint64_t* out_len,
                               const char* context) {
    if (!value || !buf || !out_len) {
        set_error_detail(context, "invalid buffer");
        return -1;
    }
    size_t length = strlen(value);
    *out_len = (uint64_t)length;
    if (cap <= (uint64_t)length || length == SIZE_MAX) {
        set_error_detail(context, "buffer too small");
        return -1;
    }
    memcpy(buf, value, length + 1);
    return 0;
}

#if !defined(_WIN32)
static int64_t timespec_to_ns(int64_t seconds, int64_t nanoseconds) {
    if (seconds > INT64_MAX / INT64_C(1000000000)) return INT64_MAX;
    if (seconds < INT64_MIN / INT64_C(1000000000)) return INT64_MIN;
    return seconds * INT64_C(1000000000) + nanoseconds;
}
#endif

int64_t keel_host_open(const char* path, uint64_t flags, uint64_t mode) {
    if (!path || !*path || !(flags & (KEEL_HOST_OPEN_READ | KEEL_HOST_OPEN_WRITE))) {
        set_error_detail("open", "invalid path or access flags");
        return -1;
    }
    if (flags & (KEEL_HOST_OPEN_TRUNCATE | KEEL_HOST_OPEN_APPEND) &&
        !(flags & KEEL_HOST_OPEN_WRITE)) {
        set_error_detail("open", "truncate and append require write access");
        return -1;
    }
#if defined(_WIN32)
    (void)mode;
    wchar_t* wide = widen_utf8(path, "open");
    if (!wide) return -1;
    DWORD access = 0;
    if (flags & KEEL_HOST_OPEN_READ) access |= GENERIC_READ;
    if (flags & KEEL_HOST_OPEN_APPEND) access |= FILE_APPEND_DATA;
    else if (flags & KEEL_HOST_OPEN_WRITE) access |= GENERIC_WRITE;
    DWORD disposition;
    if (flags & KEEL_HOST_OPEN_EXCLUSIVE) {
        if (!(flags & KEEL_HOST_OPEN_CREATE)) {
            free(wide);
            set_error_detail("open", "exclusive requires create");
            return -1;
        }
        disposition = CREATE_NEW;
    } else if (flags & KEEL_HOST_OPEN_TRUNCATE) {
        disposition = flags & KEEL_HOST_OPEN_CREATE ? CREATE_ALWAYS : TRUNCATE_EXISTING;
    } else if (flags & KEEL_HOST_OPEN_CREATE) {
        disposition = OPEN_ALWAYS;
    } else {
        disposition = OPEN_EXISTING;
    }
    const int truncate_append =
        (flags & (KEEL_HOST_OPEN_APPEND | KEEL_HOST_OPEN_TRUNCATE)) ==
            (KEEL_HOST_OPEN_APPEND | KEEL_HOST_OPEN_TRUNCATE) &&
        !(flags & KEEL_HOST_OPEN_EXCLUSIVE);
    if (truncate_append) {
        disposition = flags & KEEL_HOST_OPEN_CREATE ? OPEN_ALWAYS : OPEN_EXISTING;
    }
    const DWORD share = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE;
    HANDLE handle = CreateFileW(wide, access, share, NULL, disposition, FILE_ATTRIBUTE_NORMAL,
                                NULL);
    if (handle == INVALID_HANDLE_VALUE) {
        set_windows_error("open");
        free(wide);
        return -1;
    }
    free(wide);
    if (truncate_append) {
        HANDLE truncator = ReOpenFile(handle, GENERIC_WRITE, share, 0);
        FILE_END_OF_FILE_INFO eof = {0};
        DWORD error = ERROR_SUCCESS;
        if (truncator == INVALID_HANDLE_VALUE) {
            error = GetLastError();
        } else {
            if (!SetFileInformationByHandle(truncator, FileEndOfFileInfo, &eof, sizeof(eof))) {
                error = GetLastError();
            }
            CloseHandle(truncator);
        }
        if (error != ERROR_SUCCESS) {
            CloseHandle(handle);
            set_windows_error_code("open", error);
            return -1;
        }
    }
    if ((flags & KEEL_HOST_OPEN_APPEND) && (flags & KEEL_HOST_OPEN_READ)) {
        LARGE_INTEGER end = {0};
        if (!SetFilePointerEx(handle, end, NULL, FILE_END)) {
            set_windows_error("open");
            CloseHandle(handle);
            return -1;
        }
    }
    int64_t result = (int64_t)(intptr_t)handle;
    if (result < 0) {
        CloseHandle(handle);
        set_error_detail("open", "handle does not fit the shim ABI");
        return -1;
    }
    return result;
#else
    int open_flags = 0;
    if ((flags & (KEEL_HOST_OPEN_READ | KEEL_HOST_OPEN_WRITE)) ==
        (KEEL_HOST_OPEN_READ | KEEL_HOST_OPEN_WRITE)) {
        open_flags |= O_RDWR;
    } else if (flags & KEEL_HOST_OPEN_WRITE) {
        open_flags |= O_WRONLY;
    } else {
        open_flags |= O_RDONLY;
    }
    if (flags & KEEL_HOST_OPEN_CREATE) open_flags |= O_CREAT;
    if (flags & KEEL_HOST_OPEN_TRUNCATE) open_flags |= O_TRUNC;
    if (flags & KEEL_HOST_OPEN_APPEND) open_flags |= O_APPEND;
    if (flags & KEEL_HOST_OPEN_EXCLUSIVE) {
        if (!(flags & KEEL_HOST_OPEN_CREATE)) {
            set_error_detail("open", "exclusive requires create");
            return -1;
        }
        open_flags |= O_EXCL;
    }
    int fd = open(path, open_flags | O_CLOEXEC, (mode_t)mode);
    if (fd < 0) set_errno_error("open");
    return fd;
#endif
}

int64_t keel_host_read(int64_t handle, void* buf, uint64_t len) {
    if (handle < 0 || (!buf && len != 0) || len > SIZE_MAX) {
        set_error_detail("read", "invalid handle or buffer");
        return -1;
    }
    if (len == 0) return 0;
#if defined(_WIN32)
    DWORD chunk = len > UINT32_MAX ? UINT32_MAX : (DWORD)len;
    DWORD count = 0;
    if (!ReadFile((HANDLE)(intptr_t)handle, buf, chunk, &count, NULL)) {
        DWORD error = GetLastError();
        if (error == ERROR_BROKEN_PIPE || error == ERROR_HANDLE_EOF) return 0;
        set_windows_error_code("read", error);
        return -1;
    }
    return (int64_t)count;
#else
    ssize_t count;
    do {
        count = read((int)handle, buf, (size_t)len);
    } while (count < 0 && errno == EINTR);
    if (count < 0) set_errno_error("read");
    return (int64_t)count;
#endif
}

#if !defined(_WIN32)
static int sigpipe_is_pending(void) {
    sigset_t pending;
    return sigpending(&pending) == 0 && sigismember(&pending, SIGPIPE) == 1;
}

static void discard_pending_sigpipe(const sigset_t* set) {
#if defined(__APPLE__)
    int signal = 0;
    (void)sigwait(set, &signal);
#else
    const struct timespec timeout = {0, 0};
    while (sigtimedwait(set, NULL, &timeout) < 0 && errno == EINTR) {}
#endif
}

static ssize_t write_without_sigpipe(int fd, const void* buf, size_t len) {
    sigset_t set;
    sigset_t previous;
    sigemptyset(&set);
    sigaddset(&set, SIGPIPE);
    int mask_error = pthread_sigmask(SIG_BLOCK, &set, &previous);
    if (mask_error != 0) {
        errno = mask_error;
        return -1;
    }
    const int was_pending = sigpipe_is_pending();
    ssize_t count;
    do {
        count = write(fd, buf, len);
    } while (count < 0 && errno == EINTR);
    const int saved_errno = errno;
    /* Linux can queue SIGPIPE after transferring part of the buffer. */
    if (!was_pending && sigpipe_is_pending()) {
        discard_pending_sigpipe(&set);
    }
    (void)pthread_sigmask(SIG_SETMASK, &previous, NULL);
    errno = saved_errno;
    return count;
}
#endif

int64_t keel_host_write(int64_t handle, const void* buf, uint64_t len) {
    if (handle < 0 || (!buf && len != 0) || len > SIZE_MAX) {
        set_error_detail("write", "invalid handle or buffer");
        return -1;
    }
    if (len == 0) return 0;
#if defined(_WIN32)
    DWORD chunk = len > UINT32_MAX ? UINT32_MAX : (DWORD)len;
    DWORD count = 0;
    if (!WriteFile((HANDLE)(intptr_t)handle, buf, chunk, &count, NULL)) {
        set_windows_error("write");
        return -1;
    }
    return (int64_t)count;
#else
    ssize_t count = write_without_sigpipe((int)handle, buf, (size_t)len);
    if (count < 0) set_errno_error("write");
    return (int64_t)count;
#endif
}

int64_t keel_host_close(int64_t handle) {
    if (handle < 0) {
        set_error_detail("close", "invalid handle");
        return -1;
    }
#if defined(_WIN32)
    if (!CloseHandle((HANDLE)(intptr_t)handle)) {
        set_windows_error("close");
        return -1;
    }
    return 0;
#else
    if (close((int)handle) != 0) {
        set_errno_error("close");
        return -1;
    }
    return 0;
#endif
}

int64_t keel_host_stat_with_identity(const char* path, keel_host_stat_t* out,
                                     uint64_t* device, uint64_t* inode) {
    if (device) *device = 0;
    if (inode) *inode = 0;
    if (!path || !*path || !out) {
        set_error_detail("stat", "invalid path or output");
        return -1;
    }
    memset(out, 0, sizeof(*out));
#if defined(_WIN32)
    wchar_t* wide = widen_utf8(path, "stat");
    if (!wide) return -1;
    WIN32_FILE_ATTRIBUTE_DATA data;
    if (!GetFileAttributesExW(wide, GetFileExInfoStandard, &data)) {
        set_windows_error("stat");
        free(wide);
        return -1;
    }
    DWORD attributes = GetFileAttributesW(wide);
    free(wide);
    if (attributes == INVALID_FILE_ATTRIBUTES) {
        set_windows_error("stat");
        return -1;
    }
    out->size = ((uint64_t)data.nFileSizeHigh << 32) | data.nFileSizeLow;
    ULARGE_INTEGER modified;
    modified.HighPart = data.ftLastWriteTime.dwHighDateTime;
    modified.LowPart = data.ftLastWriteTime.dwLowDateTime;
    ULARGE_INTEGER created;
    created.HighPart = data.ftCreationTime.dwHighDateTime;
    created.LowPart = data.ftCreationTime.dwLowDateTime;
    const uint64_t epoch_100ns = UINT64_C(116444736000000000);
    out->mtime_ns = modified.QuadPart < epoch_100ns
                        ? 0
                        : (int64_t)((modified.QuadPart - epoch_100ns) * UINT64_C(100));
    out->ctime_ns = created.QuadPart < epoch_100ns
                        ? 0
                        : (int64_t)((created.QuadPart - epoch_100ns) * UINT64_C(100));
    out->is_symlink = (attributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
    out->is_dir = !out->is_symlink && (attributes & FILE_ATTRIBUTE_DIRECTORY) != 0;
    out->is_file = !out->is_symlink && !out->is_dir;
    return 0;
#else
    struct stat status;
    if (lstat(path, &status) != 0) {
        set_errno_error("stat");
        return -1;
    }
#if defined(__APPLE__)
    const struct timespec modified = status.st_mtimespec;
    const struct timespec changed = status.st_ctimespec;
#else
    const struct timespec modified = status.st_mtim;
    const struct timespec changed = status.st_ctim;
#endif
    if (device) *device = (uint64_t)status.st_dev;
    if (inode) *inode = (uint64_t)status.st_ino;
    out->size = (uint64_t)status.st_size;
    out->mtime_ns = timespec_to_ns((int64_t)modified.tv_sec, (int64_t)modified.tv_nsec);
    out->ctime_ns = timespec_to_ns((int64_t)changed.tv_sec, (int64_t)changed.tv_nsec);
    out->is_dir = S_ISDIR(status.st_mode);
    out->is_file = S_ISREG(status.st_mode);
    out->is_symlink = S_ISLNK(status.st_mode);
    return 0;
#endif
}

int64_t keel_host_stat(const char* path, keel_host_stat_t* out) {
    return keel_host_stat_with_identity(path, out, NULL, NULL);
}

int64_t keel_host_is_executable(const char* path) {
    if (!path || !*path) return 0;
#if defined(_WIN32)
    wchar_t* wide = widen_utf8(path, "access");
    if (!wide) return 0;
    DWORD attributes = GetFileAttributesW(wide);
    int available = attributes != INVALID_FILE_ATTRIBUTES &&
        !(attributes & FILE_ATTRIBUTE_DIRECTORY) && _waccess(wide, 0) == 0;
    free(wide);
    return available;
#else
    struct stat status;
    return stat(path, &status) == 0 && S_ISREG(status.st_mode) && access(path, X_OK) == 0;
#endif
}

#if defined(_WIN32)
static const wchar_t* windows_final_path(const wchar_t* extended, wchar_t ordinary[MAX_PATH]) {
    if (wcsncmp(extended, L"\\\\?\\", 4) != 0) return extended;
    const wchar_t* path = extended + 4;
    size_t length = wcslen(path);
    if (_wcsnicmp(path, L"UNC\\", 4) == 0) {
        path += 4;
        length -= 4;
        if (length + 2 >= MAX_PATH) return extended;
        ordinary[0] = ordinary[1] = L'\\';
        wmemcpy(ordinary + 2, path, length + 1);
    } else {
        if (length < 3 || !ascii_letter(path[0]) || path[1] != L':' || path[2] != L'\\' ||
            length >= MAX_PATH) {
            return extended;
        }
        wmemcpy(ordinary, path, length + 1);
    }

    /* Ordinary Win32 paths undergo normalization, including DOS device-name handling. */
    wchar_t normalized[MAX_PATH];
    DWORD size = GetFullPathNameW(ordinary, MAX_PATH, normalized, NULL);
    return size && size < MAX_PATH && wcscmp(ordinary, normalized) == 0 ? ordinary : extended;
}

static int64_t windows_handle_path(HANDLE handle, char* buf, uint64_t cap, uint64_t* out_len,
                                   const char* operation) {
    const DWORD flags = FILE_NAME_NORMALIZED | VOLUME_NAME_DOS;
    DWORD capacity = GetFinalPathNameByHandleW(handle, NULL, 0, flags);
    if (!capacity) {
        set_windows_error(operation);
        return -1;
    }
    wchar_t* resolved = malloc((size_t)capacity * sizeof(*resolved));
    if (!resolved) {
        set_error_detail(operation, "out of memory");
        return -1;
    }
    DWORD length = GetFinalPathNameByHandleW(handle, resolved, capacity, flags);
    if (!length || length >= capacity) {
        if (!length) set_windows_error(operation);
        else set_error_detail(operation, "path changed while resolving the handle");
        free(resolved);
        return -1;
    }
    wchar_t ordinary[MAX_PATH];
    char* utf8 = narrow_utf8(windows_final_path(resolved, ordinary), operation);
    int64_t result = utf8 ? copy_string_out(utf8, buf, cap, out_len, operation) : -1;
    free(resolved);
    free(utf8);
    return result;
}
#endif

int64_t keel_host_realpath(const char* path, char* buf, uint64_t cap, uint64_t* out_len) {
    if (!path || !*path) {
        set_error_detail("realpath", "invalid path");
        return -1;
    }
#if defined(_WIN32)
    wchar_t* wide = widen_utf8(path, "realpath");
    if (!wide) return -1;
    HANDLE handle = CreateFileW(wide, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (handle == INVALID_HANDLE_VALUE) {
        set_windows_error("realpath");
        free(wide);
        return -1;
    }
    free(wide);
    int64_t result = windows_handle_path(handle, buf, cap, out_len, "realpath");
    CloseHandle(handle);
    return result;
#else
    char* resolved = realpath(path, NULL);
    if (!resolved) {
        set_errno_error("realpath");
        return -1;
    }
    int64_t result = copy_string_out(resolved, buf, cap, out_len, "realpath");
    free(resolved);
    return result;
#endif
}

int64_t keel_host_file_path(int64_t handle, char* buf, uint64_t cap, uint64_t* out_len) {
#if defined(_WIN32)
    HANDLE file = (HANDLE)(intptr_t)handle;
    BY_HANDLE_FILE_INFORMATION info;
    if (GetFileType(file) != FILE_TYPE_DISK || !GetFileInformationByHandle(file, &info) ||
        (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)) {
        set_error_detail("file path", "handle does not refer to a regular file");
        return -1;
    }
    return windows_handle_path(file, buf, cap, out_len, "file path");
#else
    if (handle < 0 || handle > INT_MAX) {
        set_error_detail("file path", "invalid file handle");
        return -1;
    }
    struct stat status;
    const int fd = (int)handle;
    if (fstat(fd, &status) != 0) {
        set_errno_error("file path");
        return -1;
    }
    if (!S_ISREG(status.st_mode)) {
        set_error_detail("file path", "handle does not refer to a regular file");
        return -1;
    }
#if defined(__APPLE__)
    char path[MAXPATHLEN];
    if (fcntl(fd, F_GETPATH, path) != -1) return copy_string_out(path, buf, cap, out_len, "file path");
    set_errno_error("file path");
#elif defined(__linux__)
    char link[64];
    char path[PATH_MAX];
    snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    ssize_t length = readlink(link, path, sizeof(path));
    if (length >= 0 && (size_t)length < sizeof(path)) {
        path[length] = '\0';
        return copy_string_out(path, buf, cap, out_len, "file path");
    }
    if (length < 0) set_errno_error("file path");
    else set_error_detail("file path", "path is too long");
#else
    (void)buf;
    (void)cap;
    (void)out_len;
    set_error_detail("file path", "unsupported platform");
#endif
    return -1;
#endif
}

#if defined(_WIN32)
typedef struct {
    HANDLE find;
    WIN32_FIND_DATAW data;
    int active;
    int first;
} host_dir_t;
#else
typedef struct {
    DIR* stream;
} host_dir_t;
#endif

int64_t keel_host_opendir(const char* path) {
    if (!path || !*path) {
        set_error_detail("opendir", "invalid path");
        return -1;
    }
    host_dir_t* dir = calloc(1, sizeof(*dir));
    if (!dir) {
        set_error_detail("opendir", "out of memory");
        return -1;
    }
#if defined(_WIN32)
    dir->find = INVALID_HANDLE_VALUE;
    size_t length = strlen(path);
    char* pattern = malloc(length + 3);
    if (!pattern) {
        free(dir);
        set_error_detail("opendir", "out of memory");
        return -1;
    }
    memcpy(pattern, path, length);
    pattern[length] = '\\';
    pattern[length + 1] = '*';
    pattern[length + 2] = '\0';
    wchar_t* wide = widen_utf8(pattern, "opendir");
    free(pattern);
    if (!wide) {
        free(dir);
        return -1;
    }
    dir->find = FindFirstFileW(wide, &dir->data);
    free(wide);
    if (dir->find == INVALID_HANDLE_VALUE) {
        if (GetLastError() == ERROR_FILE_NOT_FOUND) {
            dir->active = 0;
            return (int64_t)(intptr_t)dir;
        }
        set_windows_error("opendir");
        free(dir);
        return -1;
    }
    dir->active = 1;
    dir->first = 1;
#else
    dir->stream = opendir(path);
    if (!dir->stream) {
        set_errno_error("opendir");
        free(dir);
        return -1;
    }
#endif
    return (int64_t)(intptr_t)dir;
}

int64_t keel_host_readdir_next(int64_t handle, char* name, uint64_t cap, uint64_t* out_len) {
    if (handle < 0) {
        set_error_detail("readdir", "invalid directory handle");
        return -1;
    }
    host_dir_t* dir = (host_dir_t*)(intptr_t)handle;
#if defined(_WIN32)
    while (dir->active) {
        if (!dir->first) {
            if (!FindNextFileW(dir->find, &dir->data)) {
                if (GetLastError() == ERROR_NO_MORE_FILES) {
                    dir->active = 0;
                    break;
                }
                set_windows_error("readdir");
                return -1;
            }
        }
        dir->first = 0;
        if (wcscmp(dir->data.cFileName, L".") == 0 || wcscmp(dir->data.cFileName, L"..") == 0)
            continue;
        char* utf8 = narrow_utf8(dir->data.cFileName, "readdir");
        if (!utf8) return -1;
        int64_t result = copy_string_out(utf8, name, cap, out_len, "readdir");
        free(utf8);
        return result == 0 ? 1 : -1;
    }
#else
    for (;;) {
        errno = 0;
        struct dirent* entry = readdir(dir->stream);
        if (!entry) {
            if (errno) {
                set_errno_error("readdir");
                return -1;
            }
            break;
        }
        if (strcmp(entry->d_name, ".") == 0 || strcmp(entry->d_name, "..") == 0) continue;
        return copy_string_out(entry->d_name, name, cap, out_len, "readdir") == 0 ? 1 : -1;
    }
#endif
    if (out_len) *out_len = 0;
    return 0;
}

int64_t keel_host_closedir(int64_t handle) {
    if (handle < 0) {
        set_error_detail("closedir", "invalid directory handle");
        return -1;
    }
    host_dir_t* dir = (host_dir_t*)(intptr_t)handle;
    int64_t result = 0;
#if defined(_WIN32)
    if (dir->find != INVALID_HANDLE_VALUE && !FindClose(dir->find)) {
        set_windows_error("closedir");
        result = -1;
    }
#else
    if (closedir(dir->stream) != 0) {
        set_errno_error("closedir");
        result = -1;
    }
#endif
    free(dir);
    return result;
}

#if defined(_WIN32)
static int make_one_dir(const char* path) {
    wchar_t* wide = widen_utf8(path, "mkdir");
    if (!wide) return -1;
    BOOL created = CreateDirectoryW(wide, NULL);
    DWORD error = created ? ERROR_SUCCESS : GetLastError();
    free(wide);
    if (!created) {
        if (error == ERROR_ALREADY_EXISTS) return 1;
        set_windows_error_code("mkdir", error);
        return -1;
    }
    return 0;
}

static int path_is_directory(const char* path) {
    wchar_t* wide = widen_utf8(path, "mkdir");
    if (!wide) return 0;
    DWORD attributes = GetFileAttributesW(wide);
    free(wide);
    return attributes != INVALID_FILE_ATTRIBUTES && (attributes & FILE_ATTRIBUTE_DIRECTORY);
}

static int unc_root_is_directory(const char* path) {
    wchar_t* wide = widen_utf8(path, "mkdir");
    if (!wide) return 0;
    /* GetFileAttributesW cannot query a share root. */
    HANDLE handle = CreateFileW(wide, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (handle == INVALID_HANDLE_VALUE) {
        set_windows_error("mkdir");
        free(wide);
        return 0;
    }
    free(wide);
    BY_HANDLE_FILE_INFORMATION info;
    BOOL queried = GetFileInformationByHandle(handle, &info);
    if (!queried) set_windows_error("mkdir");
    CloseHandle(handle);
    if (!queried) return 0;
    if (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) return 1;
    set_error_detail("mkdir", "path component is not a directory");
    return 0;
}

static int path_separator(char c) { return c == '/' || c == '\\'; }

static int ascii_equal_ignoring_case(char left, char right) {
    if (left >= 'A' && left <= 'Z') left = (char)(left - 'A' + 'a');
    if (right >= 'A' && right <= 'Z') right = (char)(right - 'A' + 'a');
    return left == right;
}

static size_t windows_unc_prefix_length(const char* path) {
    if (!path_separator(path[0]) || !path_separator(path[1])) return 0;
    if ((path[2] != '?' && path[2] != '.') || !path_separator(path[3])) return 2;
    if (strlen(path) >= 8 && ascii_equal_ignoring_case(path[4], 'U') &&
        ascii_equal_ignoring_case(path[5], 'N') && ascii_equal_ignoring_case(path[6], 'C') &&
        path_separator(path[7])) {
        return 8;
    }
    return 0;
}

static size_t windows_path_root_end(const char* path) {
    size_t length = strlen(path);
    if (length >= 2 && path_separator(path[0]) && path_separator(path[1])) {
        size_t at = windows_unc_prefix_length(path);
        if (!at) {
            /* A device path's first component names its volume. */
            at = 4;
            while (at < length && !path_separator(path[at])) ++at;
            return at > 4 ? at : 0;
        }
        size_t server_start = at;
        while (at < length && !path_separator(path[at])) ++at;
        if (at == server_start || at == length) return 0;
        while (at < length && path_separator(path[at])) ++at;
        size_t share_start = at;
        while (at < length && !path_separator(path[at])) ++at;
        if (at == share_start) return 0;
        return at;
    }
    if (length >= 2 && path[1] == ':' && ascii_letter(path[0])) return 2;
    return 0;
}
#else
static int make_one_dir(const char* path) {
    if (mkdir(path, 0777) == 0) return 0;
    if (errno == EEXIST) return 1;
    set_errno_error("mkdir");
    return -1;
}

static int path_is_directory(const char* path) {
    struct stat status;
    return stat(path, &status) == 0 && S_ISDIR(status.st_mode);
}

static int path_separator(char c) { return c == '/'; }
#endif

int64_t keel_host_mkdir_p(const char* path) {
    if (!path || !*path) {
        set_error_detail("mkdir", "invalid path");
        return -1;
    }
    size_t length = strlen(path);
    char* copy = malloc(length + 2);
    if (!copy) {
        set_error_detail("mkdir", "out of memory");
        return -1;
    }
    memcpy(copy, path, length + 1);
    while (length > 1 && path_separator(copy[length - 1])) copy[--length] = '\0';
    size_t start = 1;
#if defined(_WIN32)
    size_t root_end = windows_path_root_end(copy);
    start = root_end;
    while (start < length && path_separator(copy[start])) ++start;
    if (start == 0) start = 1;
    if (root_end > 0 && start >= length) {
        int exists;
        if (windows_unc_prefix_length(copy)) {
            copy[length] = '\\';
            copy[length + 1] = '\0';
            exists = unc_root_is_directory(copy);
        } else {
            exists = path_is_directory(copy);
            if (!exists) set_error_detail("mkdir", "path component is not a directory");
        }
        free(copy);
        return exists ? 0 : -1;
    }
#endif
    for (size_t end = start; end <= length; ++end) {
        if (end != length && !path_separator(copy[end])) continue;
        char saved = copy[end];
        copy[end] = '\0';
        size_t part = strlen(copy);
#if defined(_WIN32)
        int skip = part == 0 || (part == 2 && copy[1] == ':');
#else
        int skip = part == 0;
#endif
        if (!skip) {
            int made = make_one_dir(copy);
            if (made < 0) {
                free(copy);
                return -1;
            }
            if (made > 0 && !path_is_directory(copy)) {
                set_error_detail("mkdir", "path component is not a directory");
                free(copy);
                return -1;
            }
        }
        copy[end] = saved;
        if (end == length) break;
    }
    free(copy);
    return 0;
}

int64_t keel_host_copy_file(const char* from, const char* to) {
    if (!from || !to || !*from || !*to) {
        set_error_detail("copy", "invalid path");
        return -1;
    }
#if defined(_WIN32)
    wchar_t* source = widen_utf8(from, "copy");
    wchar_t* destination = source ? widen_utf8(to, "copy") : NULL;
    if (!destination) {
        free(source);
        return -1;
    }
    BOOL copied = CopyFileExW(source, destination, NULL, NULL, NULL,
                              COPY_FILE_COPY_SYMLINK | COPY_FILE_FAIL_IF_EXISTS);
    if (copied) {
        const DWORD attributes = GetFileAttributesW(destination);
        if (attributes != INVALID_FILE_ATTRIBUTES && (attributes & FILE_ATTRIBUTE_READONLY) &&
            !(attributes & FILE_ATTRIBUTE_REPARSE_POINT)) {
            const DWORD writable = attributes & ~FILE_ATTRIBUTE_READONLY;
            copied = SetFileAttributesW(destination, writable ? writable : FILE_ATTRIBUTE_NORMAL);
        }
    }
    if (!copied) set_windows_error("copy");
    free(source);
    free(destination);
    return copied ? 0 : -1;
#else
    struct stat info;
    if (lstat(from, &info) != 0) {
        set_errno_error("copy");
        return -1;
    }
    if (S_ISLNK(info.st_mode)) {
        char target[PATH_MAX + 1];
        const ssize_t size = readlink(from, target, sizeof(target));
        if (size < 0 || (size_t)size >= sizeof(target)) {
            set_errno_code("copy link", size < 0 ? errno : ENAMETOOLONG);
            return -1;
        }
        target[size] = '\0';
        if (symlink(target, to) == 0) return 0;
        set_errno_error("copy link");
        return -1;
    }
    if (!S_ISREG(info.st_mode)) {
        set_error_detail("copy", "expected a regular file or symbolic link");
        return -1;
    }
    const int64_t input = keel_host_open(from, KEEL_HOST_OPEN_READ, 0);
    if (input < 0) return -1;
    const int64_t output = keel_host_open(to, KEEL_HOST_OPEN_WRITE | KEEL_HOST_OPEN_CREATE |
                                             KEEL_HOST_OPEN_EXCLUSIVE, 0600);
    int failed = output < 0;
    char buffer[65536];
    while (!failed) {
        const int64_t count = keel_host_read(input, buffer, sizeof(buffer));
        if (count <= 0) {
            failed = count < 0;
            break;
        }
        for (int64_t offset = 0; offset < count;) {
            const int64_t written = keel_host_write(output, buffer + offset, (uint64_t)(count - offset));
            if (written <= 0) {
                if (written == 0) set_error_detail("copy", "write made no progress");
                failed = 1;
                break;
            }
            offset += written;
        }
    }
    if (!failed && fchmod((int)output, info.st_mode & 0777) != 0) {
        set_errno_error("copy permissions");
        failed = 1;
    }
    if (keel_host_close(input) != 0) failed = 1;
    if (output >= 0) {
        if (keel_host_close(output) != 0) failed = 1;
        if (failed) (void)unlink(to);
    }
    return failed ? -1 : 0;
#endif
}

int64_t keel_host_rename(const char* from, const char* to) {
    if (!from || !to || !*from || !*to) {
        set_error_detail("rename", "invalid path");
        return -1;
    }
#if defined(_WIN32)
    wchar_t* old_wide = widen_utf8(from, "rename");
    wchar_t* new_wide = old_wide ? widen_utf8(to, "rename") : NULL;
    if (!new_wide) {
        free(old_wide);
        return -1;
    }
    BOOL renamed = MoveFileExW(old_wide, new_wide, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH);
    free(old_wide);
    free(new_wide);
    if (!renamed) {
        set_windows_error("rename");
        return -1;
    }
    return 0;
#else
    if (rename(from, to) != 0) {
        set_errno_error("rename");
        return -1;
    }
    return 0;
#endif
}

int64_t keel_host_unlink(const char* path) {
    if (!path || !*path) {
        set_error_detail("unlink", "invalid path");
        return -1;
    }
#if defined(_WIN32)
    wchar_t* wide = widen_utf8(path, "unlink");
    if (!wide) return -1;
    BOOL removed = DeleteFileW(wide);
    free(wide);
    if (!removed) {
        set_windows_error("unlink");
        return -1;
    }
    return 0;
#else
    if (unlink(path) != 0) {
        set_errno_error("unlink");
        return -1;
    }
    return 0;
#endif
}

int64_t keel_host_rmdir(const char* path) {
    if (!path || !*path) {
        set_error_detail("rmdir", "invalid path");
        return -1;
    }
#if defined(_WIN32)
    wchar_t* wide = widen_utf8(path, "rmdir");
    if (!wide) return -1;
    BOOL removed = RemoveDirectoryW(wide);
    free(wide);
    if (!removed) {
        set_windows_error("rmdir");
        return -1;
    }
    return 0;
#else
    if (rmdir(path) != 0) {
        set_errno_error("rmdir");
        return -1;
    }
    return 0;
#endif
}

#if defined(_WIN32)
static int append_windows_arg(wchar_t* line, size_t* used, const wchar_t* arg) {
    size_t at = *used;
    if (at && at + 1 >= 32767) return -1;
    if (at) line[at++] = L' ';
    if (at + 2 >= 32767) return -1;
    line[at++] = L'"';
    size_t backslashes = 0;
    for (; *arg; ++arg) {
        if (*arg == L'\\') {
            ++backslashes;
            continue;
        }
        size_t count = *arg == L'"' ? backslashes * 2 + 1 : backslashes;
        if (at + count + 4 >= 32767) return -1;
        while (count--) line[at++] = L'\\';
        line[at++] = *arg;
        backslashes = 0;
    }
    if (at + backslashes * 2 + 4 >= 32767) return -1;
    while (backslashes--) {
        line[at++] = L'\\';
        line[at++] = L'\\';
    }
    line[at++] = L'"';
    line[at] = L'\0';
    *used = at;
    return 0;
}

static wchar_t* windows_command_line(const char* const* argv) {
    wchar_t* line = malloc(32767 * sizeof(*line));
    if (!line) {
        set_error_detail("spawn", "out of memory");
        return NULL;
    }
    line[0] = L'\0';
    size_t used = 0;
    for (size_t i = 0; argv[i]; ++i) {
        wchar_t* arg = widen_utf8(argv[i], "spawn");
        if (!arg || append_windows_arg(line, &used, arg) != 0) {
            free(arg);
            free(line);
            if (arg) set_error_detail("spawn", "command line is too long");
            return NULL;
        }
        free(arg);
    }
    return line;
}

static int windows_explicit_relative_path(const char* path) {
    if (path_separator(path[0]) && path_separator(path[1])) return 0;
    if (ascii_letter(path[0]) && path[1] == ':') return !path_separator(path[2]);
    return strpbrk(path, "/\\") != NULL;
}

static wchar_t* windows_full_path(const wchar_t* path) {
    DWORD capacity = GetFullPathNameW(path, 0, NULL, NULL);
    if (!capacity) {
        set_windows_error("spawn");
        return NULL;
    }
    wchar_t* full = malloc((size_t)capacity * sizeof(*full));
    if (!full) {
        set_error_detail("spawn", "out of memory");
        return NULL;
    }
    DWORD length = GetFullPathNameW(path, capacity, full, NULL);
    if (!length || length >= capacity) {
        if (!length) set_windows_error("spawn");
        else set_error_detail("spawn", "working directory changed while resolving the path");
        free(full);
        return NULL;
    }
    return full;
}

static void windows_remove_device_path_dots(char* path, size_t root_length) {
    /* Win32 skips dot-segment normalization for device paths. */
    char* root = path + root_length;
    char* out = root;
    int trailing_separator = path[strlen(path) - 1] == '\\';
    for (char* segment = root; *segment;) {
        while (*segment == '\\') ++segment;
        char* end = segment;
        while (*end && *end != '\\') ++end;
        size_t length = (size_t)(end - segment);
        if (!length) break;
        if (length == 2 && segment[0] == '.' && segment[1] == '.') {
            while (out > root && out[-1] != '\\') --out;
            if (out > root) --out;
        } else if (length != 1 || segment[0] != '.') {
            *out++ = '\\';
            memmove(out, segment, length);
            out += length;
        }
        segment = end;
    }
    if (trailing_separator || out == root) *out++ = '\\';
    *out = '\0';
}

static wchar_t* windows_child_application(const char* path, const wchar_t* cwd) {
    char* base = narrow_utf8(cwd, "spawn");
    if (!base) return NULL;
    size_t base_length = strlen(base);
    if (path_separator(path[0])) {
        base_length = windows_path_root_end(base);
        if (!base_length) {
            free(base);
            set_error_detail("spawn", "cannot determine the root of the child working directory");
            return NULL;
        }
        ++path;
    } else if (ascii_letter(path[0]) && path[1] == ':') {
        const char* drive = strncmp(base, "\\\\?\\", 4) == 0 || strncmp(base, "\\\\.\\", 4) == 0
                                ? base + 4 : base;
        if (drive[0] && drive[1] == ':' && ascii_equal_ignoring_case(path[0], drive[0])) {
            path += 2;
        } else {
            /* A different drive keeps its own current directory. */
            base_length = 0;
        }
    }

    size_t path_length = strlen(path);
    char* joined = malloc(base_length + path_length + 2);
    if (!joined) {
        free(base);
        set_error_detail("spawn", "out of memory");
        return NULL;
    }
    memcpy(joined, base, base_length);
    free(base);
    if (base_length && !path_separator(joined[base_length - 1])) joined[base_length++] = '\\';
    memcpy(joined + base_length, path, path_length + 1);
    for (char* at = joined; *at; ++at) {
        if (*at == '/') *at = '\\';
    }
    int device = strncmp(joined, "\\\\?\\", 4) == 0 || strncmp(joined, "\\\\.\\", 4) == 0;
    if (device) {
        size_t root_length = windows_path_root_end(joined);
        if (root_length) windows_remove_device_path_dots(joined, root_length);
    }
    wchar_t* wide = widen_utf8(joined, "spawn");
    free(joined);
    if (!wide || device) return wide;
    wchar_t* full = windows_full_path(wide);
    free(wide);
    return full;
}

static wchar_t* windows_environment(const char* const* envp) {
    if (!envp) return NULL;
    size_t characters = 2;
    for (size_t i = 0; envp[i]; ++i) {
        size_t length = strlen(envp[i]) + 1;
        if (characters > SIZE_MAX - length) {
            set_error_detail("spawn", "environment is too large");
            return NULL;
        }
        characters += length;
    }
    wchar_t* block = malloc(characters * sizeof(*block));
    if (!block) {
        set_error_detail("spawn", "out of memory");
        return NULL;
    }
    size_t used = 0;
    for (size_t i = 0; envp[i]; ++i) {
        int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, envp[i], -1, NULL, 0);
        if (length < 1 ||
            MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, envp[i], -1, block + used,
                                (int)(characters - used)) != length) {
            set_error_detail("spawn", "invalid UTF-8 environment");
            free(block);
            return NULL;
        }
        used += (size_t)length;
    }
    block[used] = L'\0';
    block[used + 1] = L'\0';
    return block;
}

static int duplicate_inheritable(HANDLE source, HANDLE* out) {
    *out = NULL;
    if (!source || source == INVALID_HANDLE_VALUE) return -1;
    return DuplicateHandle(GetCurrentProcess(), source, GetCurrentProcess(), out, 0, TRUE,
                           DUPLICATE_SAME_ACCESS)
               ? 0
               : -1;
}
#else
static pthread_mutex_t host_pipe_fork_lock = PTHREAD_MUTEX_INITIALIZER;

static void lock_pipe_fork(void) {
    (void)pthread_mutex_lock(&host_pipe_fork_lock);
}

static void unlock_pipe_fork(void) {
    (void)pthread_mutex_unlock(&host_pipe_fork_lock);
}

static int set_fd_cloexec(int fd) {
    int flags = fcntl(fd, F_GETFD);
    return flags < 0 ? -1 : fcntl(fd, F_SETFD, flags | FD_CLOEXEC);
}

static int make_pipe_cloexec(int ends[2]) {
#if defined(__linux__)
    if (pipe2(ends, O_CLOEXEC) != 0) return -1;
#else
    if (pipe(ends) != 0) return -1;
    if (set_fd_cloexec(ends[0]) != 0 || set_fd_cloexec(ends[1]) != 0) goto fail;
#endif
    for (int i = 0; i < 2; ++i) {
        if (ends[i] < 3) {
            int moved = fcntl(ends[i], F_DUPFD_CLOEXEC, 3);
            if (moved < 0) goto fail;
            close(ends[i]);
            ends[i] = moved;
        }
    }
    return 0;
fail:
    close(ends[0]);
    close(ends[1]);
    ends[0] = ends[1] = -1;
    return -1;
}

static char* join_paths(const char* left, const char* right) {
    size_t left_length = strlen(left);
    size_t right_length = strlen(right);
    int add_separator = left_length > 0 && left[left_length - 1] != '/';
    if (left_length > SIZE_MAX - right_length - (size_t)add_separator - 1) return NULL;
    size_t capacity = left_length + (size_t)add_separator + right_length + 1;
    char* joined = malloc(capacity);
    if (!joined) return NULL;
    size_t at = 0;
    if (left_length) {
        memcpy(joined, left, left_length);
        at = left_length;
    }
    if (add_separator) joined[at++] = '/';
    memcpy(joined + at, right, right_length + 1);
    return joined;
}

static char* child_search_base(const char* cwd) {
    if (cwd && cwd[0] == '/') {
        size_t length = strlen(cwd);
        char* absolute = malloc(length + 1);
        if (absolute) memcpy(absolute, cwd, length + 1);
        return absolute;
    }
    char* parent = getcwd(NULL, 0);
    if (!parent || !cwd) return parent;
    char* base = join_paths(parent, cwd);
    free(parent);
    return base;
}

static char* find_executable(const char* name, const char* const* envp, const char* cwd) {
    if (strchr(name, '/')) return NULL;
    const char* search = NULL;
    if (envp) {
        for (size_t i = 0; envp[i]; ++i) {
            if (strncmp(envp[i], "PATH=", 5) == 0) {
                search = envp[i] + 5;
                break;
            }
        }
    } else {
        search = getenv("PATH");
    }
    if (!search) search = "/usr/bin:/bin";
    char* base = child_search_base(cwd);
    for (const char* part = search;; ++part) {
        const char* end = strchr(part, ':');
        size_t directory_length = end ? (size_t)(end - part) : strlen(part);
        char* directory = NULL;
        if (directory_length > 0 && part[0] == '/') {
            directory = malloc(directory_length + 1);
            if (directory) {
                memcpy(directory, part, directory_length);
                directory[directory_length] = '\0';
            }
        } else if (directory_length > 0 && base) {
            char* relative = malloc(directory_length + 1);
            if (relative) {
                memcpy(relative, part, directory_length);
                relative[directory_length] = '\0';
                directory = join_paths(base, relative);
                free(relative);
            }
        } else if (base) {
            size_t base_length = strlen(base);
            directory = malloc(base_length + 1);
            if (directory) memcpy(directory, base, base_length + 1);
        }
        if (!directory) {
            free(base);
            set_error_detail("spawn", "out of memory");
            return NULL;
        }
        char* candidate = join_paths(directory, name);
        free(directory);
        if (!candidate) {
            free(base);
            set_error_detail("spawn", "out of memory");
            return NULL;
        }
        if (keel_host_is_executable(candidate)) {
            char* resolved = realpath(candidate, NULL);
            if (resolved) {
                free(candidate);
                free(base);
                return resolved;
            }
            free(base);
            return candidate;
        }
        free(candidate);
        if (!end) break;
        part = end;
    }
    free(base);
    return NULL;
}

typedef struct {
    int stage;
    int error;
} child_failure_t;

enum {
    CHILD_FAIL_CHDIR = 1,
    CHILD_FAIL_REDIRECT,
    CHILD_FAIL_EXEC,
};

static void child_fail(int fd, int stage) {
    child_failure_t failure = {stage, errno};
    (void)write(fd, &failure, sizeof(failure));
    _exit(127);
}

static void redirect_child_stdio(const keel_host_spawn_opts_t* opts, int error_fd) {
    const int64_t requested[3] = {opts->stdin_fd, opts->stdout_fd, opts->stderr_fd};
    int sources[3] = {-1, -1, -1};
    int temporary[3] = {-1, -1, -1};
    for (int i = 0; i < 3; ++i) {
        if (requested[i] < 0) continue;
        int source = (int)requested[i];
        if (source <= STDERR_FILENO) {
            source = fcntl(source, F_DUPFD_CLOEXEC, STDERR_FILENO + 1);
            if (source < 0) child_fail(error_fd, CHILD_FAIL_REDIRECT);
            temporary[i] = source;
        }
        sources[i] = source;
    }
    for (int i = 0; i < 3; ++i) {
        if (sources[i] >= 0 && dup2(sources[i], i) < 0) child_fail(error_fd, CHILD_FAIL_REDIRECT);
    }
    for (int i = 0; i < 3; ++i) {
        if (temporary[i] >= 0) (void)close(temporary[i]);
    }
}
#endif

int64_t keel_host_pipe(int64_t* read_fd, int64_t* write_fd) {
    if (!read_fd || !write_fd) {
        set_error_detail("pipe", "invalid output");
        return -1;
    }
    *read_fd = -1;
    *write_fd = -1;
#if defined(_WIN32)
    SECURITY_ATTRIBUTES attributes = {sizeof(attributes), NULL, FALSE};
    HANDLE read_handle = NULL;
    HANDLE write_handle = NULL;
    if (!CreatePipe(&read_handle, &write_handle, &attributes, 0)) {
        set_windows_error("pipe");
        return -1;
    }
    int64_t read_value = (int64_t)(intptr_t)read_handle;
    int64_t write_value = (int64_t)(intptr_t)write_handle;
    if (read_value < 0 || write_value < 0) {
        CloseHandle(read_handle);
        CloseHandle(write_handle);
        set_error_detail("pipe", "handle does not fit the shim ABI");
        return -1;
    }
    *read_fd = read_value;
    *write_fd = write_value;
    return 0;
#else
    int ends[2] = {-1, -1};
    lock_pipe_fork();
    if (make_pipe_cloexec(ends) != 0) {
        unlock_pipe_fork();
        set_errno_error("pipe");
        return -1;
    }
    unlock_pipe_fork();
    *read_fd = ends[0];
    *write_fd = ends[1];
    return 0;
#endif
}

int64_t keel_host_spawn(const keel_host_spawn_opts_t* opts) {
    if (!opts || !opts->argv || !opts->argv[0] || !*opts->argv[0]) {
        set_error_detail("spawn", "argv is required");
        return -1;
    }
    if (opts->stdin_fd < KEEL_HOST_INHERIT_FD || opts->stdout_fd < KEEL_HOST_INHERIT_FD ||
        opts->stderr_fd < KEEL_HOST_INHERIT_FD) {
        set_error_detail("spawn", "invalid stdio handle");
        return -1;
    }
#if defined(_WIN32)
    wchar_t* command = windows_command_line(opts->argv);
    wchar_t* environment = command ? windows_environment(opts->envp) : NULL;
    wchar_t* cwd = opts->cwd ? widen_utf8(opts->cwd, "spawn") : NULL;
    wchar_t* application = NULL;
    HANDLE child_io[3] = {NULL, NULL, NULL};
    HANDLE inherited_handles[3] = {NULL, NULL, NULL};
    DWORD inherited_count = 0;
    const int64_t requested[3] = {opts->stdin_fd, opts->stdout_fd, opts->stderr_fd};
    const DWORD standard_ids[3] = {STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE};
    LPPROC_THREAD_ATTRIBUTE_LIST attribute_list = NULL;
    int attribute_list_initialized = 0;
    int64_t process = -1;
    if (!command || (opts->envp && !environment) || (opts->cwd && !cwd)) goto done;
    if (cwd && *cwd && windows_explicit_relative_path(opts->argv[0])) {
        if (wcsncmp(cwd, L"\\\\?\\", 4) != 0 && wcsncmp(cwd, L"\\\\.\\", 4) != 0) {
            wchar_t* full_cwd = windows_full_path(cwd);
            if (!full_cwd) goto done;
            free(cwd);
            cwd = full_cwd;
        }
        application = windows_child_application(opts->argv[0], cwd);
        if (!application) goto done;
    }
    for (int i = 0; i < 3; ++i) {
        int inherited = requested[i] == KEEL_HOST_INHERIT_FD;
        HANDLE source =
            inherited ? GetStdHandle(standard_ids[i]) : (HANDLE)(intptr_t)requested[i];
        if (inherited && (!source || source == INVALID_HANDLE_VALUE)) continue;
        if (duplicate_inheritable(source, &child_io[i]) != 0) {
            if (!source || source == INVALID_HANDLE_VALUE) {
                set_error_detail("spawn", "standard handle is unavailable");
            } else {
                set_windows_error("spawn");
            }
            goto done;
        }
        inherited_handles[inherited_count++] = child_io[i];
    }
    STARTUPINFOEXW startup;
    memset(&startup, 0, sizeof(startup));
    startup.StartupInfo.cb = sizeof(STARTUPINFOW);
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    startup.StartupInfo.hStdInput = child_io[0];
    startup.StartupInfo.hStdOutput = child_io[1];
    startup.StartupInfo.hStdError = child_io[2];
    DWORD creation_flags = CREATE_UNICODE_ENVIRONMENT;
    BOOL inherit_handles = FALSE;
    if (inherited_count > 0) {
        SIZE_T attribute_size = 0;
        (void)InitializeProcThreadAttributeList(NULL, 1, 0, &attribute_size);
        attribute_list = malloc(attribute_size);
        if (!attribute_list) {
            set_error_detail("spawn", "out of memory");
            goto done;
        }
        if (!InitializeProcThreadAttributeList(attribute_list, 1, 0, &attribute_size)) {
            set_windows_error("spawn");
            goto done;
        }
        attribute_list_initialized = 1;
        if (!UpdateProcThreadAttribute(attribute_list, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                       inherited_handles,
                                       (SIZE_T)inherited_count * sizeof(HANDLE), NULL, NULL)) {
            set_windows_error("spawn");
            goto done;
        }
        startup.lpAttributeList = attribute_list;
        startup.StartupInfo.cb = sizeof(startup);
        creation_flags |= EXTENDED_STARTUPINFO_PRESENT;
        inherit_handles = TRUE;
    }
    PROCESS_INFORMATION info;
    if (!CreateProcessW(application, command, NULL, NULL, inherit_handles, creation_flags,
                        environment, cwd, &startup.StartupInfo, &info)) {
        set_windows_error("spawn");
        goto done;
    }
    CloseHandle(info.hThread);
    process = (int64_t)(intptr_t)info.hProcess;
    if (process < 0) {
        CloseHandle(info.hProcess);
        process = -1;
        set_error_detail("spawn", "handle does not fit the shim ABI");
    }
done:
    if (attribute_list_initialized) {
        DeleteProcThreadAttributeList(attribute_list);
    }
    if (attribute_list) {
        free(attribute_list);
    }
    for (int i = 0; i < 3; ++i) {
        if (child_io[i]) CloseHandle(child_io[i]);
    }
    free(command);
    free(environment);
    free(cwd);
    free(application);
    return process;
#else
    char* owned_executable = NULL;
    const char* executable = opts->argv[0];
    if (!strchr(executable, '/')) {
        owned_executable = find_executable(executable, opts->envp, opts->cwd);
        if (!owned_executable) {
            set_error_detail("spawn", "executable not found in PATH");
            return -1;
        }
        executable = owned_executable;
    }
    int errors[2] = {-1, -1};
    lock_pipe_fork();
    if (make_pipe_cloexec(errors) != 0) {
        unlock_pipe_fork();
        set_errno_error("spawn");
        free(owned_executable);
        return -1;
    }
    pid_t child = fork();
    if (child < 0) {
        unlock_pipe_fork();
        set_errno_error("spawn");
        close(errors[0]);
        close(errors[1]);
        free(owned_executable);
        return -1;
    }
    if (child == 0) {
        close(errors[0]);
        if (opts->cwd && chdir(opts->cwd) != 0) child_fail(errors[1], CHILD_FAIL_CHDIR);
        redirect_child_stdio(opts, errors[1]);
        if (opts->envp) {
            execve(executable, (char* const*)opts->argv, (char* const*)opts->envp);
        } else {
            execv(executable, (char* const*)opts->argv);
        }
        child_fail(errors[1], CHILD_FAIL_EXEC);
    }
    close(errors[1]);
    unlock_pipe_fork();
    child_failure_t failure = {0, 0};
    ssize_t count;
    do {
        count = read(errors[0], &failure, sizeof(failure));
    } while (count < 0 && errno == EINTR);
    close(errors[0]);
    if (count > 0) {
        int status;
        while (waitpid(child, &status, 0) < 0 && errno == EINTR) {}
        const char* context = failure.stage == CHILD_FAIL_CHDIR
                                  ? "spawn cwd"
                                  : failure.stage == CHILD_FAIL_REDIRECT ? "spawn redirect"
                                                                         : "spawn exec";
        set_errno_code(context, failure.error);
        free(owned_executable);
        return -1;
    }
    free(owned_executable);
    if (count < 0) {
        int status;
        kill(child, SIGKILL);
        while (waitpid(child, &status, 0) < 0 && errno == EINTR) {}
        set_errno_error("spawn");
        return -1;
    }
    return (int64_t)child;
#endif
}

static int64_t wait_process(int64_t process, int64_t* exit_code, int shell_status) {
    if (process <= 0 || !exit_code) {
        set_error_detail("wait", "invalid process or output");
        return -1;
    }
#if defined(_WIN32)
    (void)shell_status;
    HANDLE handle = (HANDLE)(intptr_t)process;
    if (WaitForSingleObject(handle, INFINITE) != WAIT_OBJECT_0) {
        set_windows_error("wait");
        return -1;
    }
    DWORD code;
    if (!GetExitCodeProcess(handle, &code)) {
        set_windows_error("wait");
        return -1;
    }
    if (!CloseHandle(handle)) {
        set_windows_error("wait");
        return -1;
    }
    *exit_code = (int64_t)code;
    return 0;
#else
    int status;
    pid_t child;
    do {
        child = waitpid((pid_t)process, &status, 0);
    } while (child < 0 && errno == EINTR);
    if (child < 0) {
        set_errno_error("wait");
        return -1;
    }
    if (WIFEXITED(status)) {
        *exit_code = WEXITSTATUS(status);
        return 0;
    }
    if (WIFSIGNALED(status)) {
        if (!shell_status) {
            set_error_detail("wait", "child terminated by signal");
            return -1;
        }
        *exit_code = 128 + WTERMSIG(status);
        return 0;
    }
    set_error_detail("wait", "child did not terminate normally");
    return -1;
#endif
}

int64_t keel_host_wait(int64_t process, int64_t* exit_code) {
    return wait_process(process, exit_code, 1);
}

static const char* environment_key_end(const char* entry) {
    // Windows drive current-directory entries start with an equals sign.
    return strchr(entry + (*entry == '='), '=');
}

static int environment_overridden(const char* entry, const char* const* overrides) {
    const char* end = environment_key_end(entry);
    if (!end) return 0;
    size_t length = (size_t)(end - entry);
    for (size_t i = 0; overrides[i]; ++i) {
        const char* replacement = overrides[i];
        const char* replacement_end = environment_key_end(replacement);
        if (!replacement_end || (size_t)(replacement_end - replacement) != length) continue;
#if defined(_WIN32)
        if (_strnicmp(entry, replacement, length) == 0) return 1;
#else
        if (memcmp(entry, replacement, length) == 0) return 1;
#endif
    }
    return 0;
}

static int64_t spawn_inherited(const keel_host_spawn_opts_t* opts, const char* const* overrides) {
    if (!overrides || !*overrides) return keel_host_spawn(opts);
    size_t count = 0;
    for (; overrides[count]; ++count) {
        if (!*overrides[count] || *overrides[count] == '=' || !environment_key_end(overrides[count])) {
            set_error_detail("spawn", "invalid environment override");
            return -1;
        }
    }
    size_t inherited_count = 0;
#if defined(_WIN32)
    wchar_t* inherited = GetEnvironmentStringsW();
    if (!inherited) {
        set_windows_error("spawn environment");
        return -1;
    }
    for (const wchar_t* p = inherited; *p; p += wcslen(p) + 1) ++inherited_count;
#else
    extern char** environ;
    while (environ && environ[inherited_count]) ++inherited_count;
#endif
    const char** merged = calloc(count + inherited_count + 1, sizeof(*merged));
    int64_t process = -1;
    if (merged) {
        memcpy(merged, overrides, count * sizeof(*merged));
        size_t used = count;
        int ok = 1;
#if defined(_WIN32)
        for (const wchar_t* p = inherited; *p; p += wcslen(p) + 1) {
            char* entry = narrow_utf8(p, "spawn environment");
            if (!entry) {
                ok = 0;
                break;
            }
            if (environment_overridden(entry, overrides)) free(entry);
            else merged[used++] = entry;
        }
#else
        for (size_t i = 0; i < inherited_count; ++i)
            if (!environment_overridden(environ[i], overrides)) merged[used++] = environ[i];
#endif
        if (ok) {
            keel_host_spawn_opts_t child = *opts;
            child.envp = merged;
            process = keel_host_spawn(&child);
        }
#if defined(_WIN32)
        for (size_t i = count; i < used; ++i) free((void*)merged[i]);
#endif
        free(merged);
    } else {
        set_error_detail("spawn environment", "out of memory");
    }
#if defined(_WIN32)
    FreeEnvironmentStringsW(inherited);
#endif
    return process;
}

int64_t keel_host_run_with_stdout(const char* const* argv, const char* const* overrides,
                                  const char* cwd, int64_t stdout_fd) {
    const keel_host_spawn_opts_t opts = {
        .argv = argv,
        .cwd = cwd && *cwd ? cwd : NULL,
        .stdin_fd = KEEL_HOST_INHERIT_FD,
        .stdout_fd = stdout_fd,
        .stderr_fd = KEEL_HOST_INHERIT_FD,
    };
    int64_t child = spawn_inherited(&opts, overrides);
    int64_t status = 0;
    if (child < 0 || wait_process(child, &status, 0) != 0) return -1;
    return status;
}

int64_t kovar_process_run(const char* const* argv, const char* const* overrides, const char* cwd) {
    return keel_host_run_with_stdout(argv, overrides, cwd, KEEL_HOST_INHERIT_FD);
}

int64_t keel_host_run_command(const char* const* argv, const char* const* overrides) {
    const keel_host_spawn_opts_t opts = {
        .argv = argv,
        .stdin_fd = KEEL_HOST_INHERIT_FD,
        .stdout_fd = KEEL_HOST_INHERIT_FD,
        .stderr_fd = KEEL_HOST_INHERIT_FD,
    };
    const int64_t child = spawn_inherited(&opts, overrides);
    int64_t status = 0;
    if (child < 0 || keel_host_wait(child, &status) != 0) return -1;
    return status;
}

int64_t keel_host_getenv(const char* name, char* buf, uint64_t cap, uint64_t* out_len) {
    if (!name || !*name || !out_len) {
        set_error_detail("getenv", "invalid name or length output");
        return -1;
    }
#if defined(_WIN32)
    wchar_t* wide = widen_utf8(name, "getenv");
    if (!wide) return -1;
    const wchar_t* value = _wgetenv(wide);
    free(wide);
    if (!value) {
        *out_len = 0;
        return 0;
    }
    char* utf8 = narrow_utf8(value, "getenv");
    if (!utf8) return -1;
    int64_t result = copy_string_out(utf8, buf, cap, out_len, "getenv");
    free(utf8);
    return result == 0 ? 1 : -1;
#else
    const char* value = getenv(name);
    if (!value) {
        *out_len = 0;
        return 0;
    }
    return copy_string_out(value, buf, cap, out_len, "getenv") == 0 ? 1 : -1;
#endif
}

int64_t keel_host_getcwd(char* buf, uint64_t cap, uint64_t* out_len) {
    if (!out_len) {
        set_error_detail("getcwd", "invalid length output");
        return -1;
    }
#if defined(_WIN32)
    wchar_t* wide = _wgetcwd(NULL, 0);
    if (!wide) {
        set_windows_error("getcwd");
        return -1;
    }
    char* utf8 = narrow_utf8(wide, "getcwd");
    free(wide);
    if (!utf8) return -1;
    int64_t result = copy_string_out(utf8, buf, cap, out_len, "getcwd");
    free(utf8);
    return result;
#else
    char* cwd = getcwd(NULL, 0);
    if (!cwd) {
        set_errno_error("getcwd");
        return -1;
    }
    int64_t result = copy_string_out(cwd, buf, cap, out_len, "getcwd");
    free(cwd);
    return result;
#endif
}

int64_t keel_host_scratch_root(const char* path, char* buf, uint64_t cap) {
    if (!path) {
        set_error_detail("scratch", "invalid path");
        return -1;
    }
    uint64_t size;
#if defined(_WIN32)
    if (*path) return copy_string_out(path, buf, cap, &size, "scratch") == 0 ? (int64_t)size : -1;
    wchar_t temp[MAX_PATH + 1];
    DWORD length = GetTempPathW((DWORD)(sizeof(temp) / sizeof(*temp)), temp);
    if (length == 0) {
        set_windows_error("GetTempPathW");
        return -1;
    }
    if (length >= sizeof(temp) / sizeof(*temp)) {
        set_error_detail("GetTempPathW", "temporary directory path is too long");
        return -1;
    }
    wchar_t root[MAX_PATH + 16];
    wcscpy(root, temp);
    wcscat(root, L"keel\\scratch");
    char* utf8 = narrow_utf8(root, "scratch");
    if (!utf8) return -1;
    const int64_t result = copy_string_out(utf8, buf, cap, &size, "scratch");
    free(utf8);
    return result == 0 ? (int64_t)size : -1;
#else
    const uid_t uid = getuid();
    char parent[64];
    snprintf(parent, sizeof(parent), "/var/tmp/keel-%llu", (unsigned long long)uid);
    const size_t length = strlen(parent);
    char fallback[sizeof(parent) + sizeof("/scratch")];
    if (!*path) {
        snprintf(fallback, sizeof(fallback), "%s/scratch", parent);
        path = fallback;
    }
    if (strncmp(path, parent, length) == 0 && (path[length] == '/' || path[length] == '\0')) {
        if (mkdir(parent, 0700) != 0 && errno != EEXIST) {
            set_errno_error("create per-user scratch parent");
            return -1;
        }
        struct stat status;
        if (lstat(parent, &status) != 0 || !S_ISDIR(status.st_mode) ||
            status.st_uid != uid || (status.st_mode & 0022) != 0) {
            set_error_detail("scratch", "unsafe per-user scratch parent");
            return -1;
        }
    }
    return copy_string_out(path, buf, cap, &size, "scratch") == 0 ? (int64_t)size : -1;
#endif
}

int64_t keel_host_stdin_fd(void) {
#if defined(_WIN32)
    return (int64_t)(intptr_t)GetStdHandle(STD_INPUT_HANDLE);
#else
    return STDIN_FILENO;
#endif
}

int64_t keel_host_stdout_fd(void) {
#if defined(_WIN32)
    return (int64_t)(intptr_t)GetStdHandle(STD_OUTPUT_HANDLE);
#else
    return STDOUT_FILENO;
#endif
}

int64_t keel_host_stderr_fd(void) {
#if defined(_WIN32)
    return (int64_t)(intptr_t)GetStdHandle(STD_ERROR_HANDLE);
#else
    return STDERR_FILENO;
#endif
}

uint64_t keel_host_monotonic_ns(void) {
#if defined(_WIN32)
    LARGE_INTEGER counter, frequency;
    if (!QueryPerformanceCounter(&counter) || !QueryPerformanceFrequency(&frequency) ||
        frequency.QuadPart <= 0) {
        set_windows_error("monotonic clock");
        return 0;
    }
    uint64_t ticks = (uint64_t)counter.QuadPart;
    uint64_t rate = (uint64_t)frequency.QuadPart;
    return (ticks / rate) * UINT64_C(1000000000) +
           ((ticks % rate) * UINT64_C(1000000000)) / rate;
#else
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        set_errno_error("monotonic clock");
        return 0;
    }
    return (uint64_t)timespec_to_ns((int64_t)now.tv_sec, (int64_t)now.tv_nsec);
#endif
}

int64_t keel_host_isatty(int64_t handle) {
    if (handle < 0) {
        set_error_detail("isatty", "invalid handle");
        return -1;
    }
#if defined(_WIN32)
    HANDLE native = (HANDLE)(intptr_t)handle;
    DWORD type = GetFileType(native);
    if (type == FILE_TYPE_UNKNOWN) {
        DWORD error = GetLastError();
        if (error != ERROR_SUCCESS) {
            set_windows_error_code("isatty", error);
            return -1;
        }
    }
    if (type != FILE_TYPE_CHAR) return 0;
    DWORD mode;
    return GetConsoleMode(native, &mode) ? 1 : 0;
#else
    int result = isatty((int)handle);
    if (result == 0 && errno != ENOTTY) {
        set_errno_error("isatty");
        return -1;
    }
    return result;
#endif
}

#include "host_bridge_fallback.inc"
