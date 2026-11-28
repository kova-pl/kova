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
#include <windows.h>
#include <direct.h>
#include <io.h>
#else
#include <dirent.h>
#include <fcntl.h>
#include <unistd.h>
#endif

#if defined(_MSC_VER)
#define KEEL_HOST_TLS __declspec(thread)
#else
#define KEEL_HOST_TLS _Thread_local
#endif

static KEEL_HOST_TLS char host_error[512];

static void set_error_detail(const char* context, const char* detail) {
    if (detail && *detail) {
        snprintf(host_error, sizeof(host_error), "%s: %s", context, detail);
    } else {
        snprintf(host_error, sizeof(host_error), "%s", context);
    }
}

#if defined(_WIN32)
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
static void set_errno_error(const char* context) {
    char detail[256];
    snprintf(detail, sizeof(detail), "%s", strerror(errno));
    set_error_detail(context, detail);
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

static int64_t timespec_to_ns(int64_t seconds, int64_t nanoseconds) {
    if (seconds > INT64_MAX / INT64_C(1000000000)) return INT64_MAX;
    if (seconds < INT64_MIN / INT64_C(1000000000)) return INT64_MIN;
    return seconds * INT64_C(1000000000) + nanoseconds;
}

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
    HANDLE handle = CreateFileW(wide, access, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                NULL, disposition, FILE_ATTRIBUTE_NORMAL, NULL);
    free(wide);
    if (handle == INVALID_HANDLE_VALUE) {
        set_windows_error("open");
        return -1;
    }
    if (flags & KEEL_HOST_OPEN_APPEND) {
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
    ssize_t count;
    do {
        count = write((int)handle, buf, (size_t)len);
    } while (count < 0 && errno == EINTR);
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

int64_t keel_host_stat(const char* path, keel_host_stat_t* out) {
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
    out->size = (uint64_t)status.st_size;
    out->mtime_ns = timespec_to_ns((int64_t)modified.tv_sec, (int64_t)modified.tv_nsec);
    out->ctime_ns = timespec_to_ns((int64_t)changed.tv_sec, (int64_t)changed.tv_nsec);
    out->is_dir = S_ISDIR(status.st_mode);
    out->is_file = S_ISREG(status.st_mode);
    out->is_symlink = S_ISLNK(status.st_mode);
    return 0;
#endif
}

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
    free(wide);
    if (handle == INVALID_HANDLE_VALUE) {
        set_windows_error("realpath");
        return -1;
    }
    DWORD needed = GetFinalPathNameByHandleW(handle, NULL, 0,
                                             FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    wchar_t* resolved = needed ? malloc(((size_t)needed + 1) * sizeof(*resolved)) : NULL;
    if (!resolved ||
        GetFinalPathNameByHandleW(handle, resolved, needed + 1,
                                  FILE_NAME_NORMALIZED | VOLUME_NAME_DOS) > needed) {
        set_windows_error("realpath");
        CloseHandle(handle);
        free(resolved);
        return -1;
    }
    CloseHandle(handle);
    wchar_t* normalized = resolved;
    if (wcsncmp(resolved, L"\\\\?\\UNC\\", 8) == 0) {
        size_t length = wcslen(resolved + 8);
        normalized = malloc((length + 3) * sizeof(*normalized));
        if (normalized) {
            normalized[0] = L'\\';
            normalized[1] = L'\\';
            memcpy(normalized + 2, resolved + 8, (length + 1) * sizeof(*normalized));
        }
    } else if (wcsncmp(resolved, L"\\\\?\\", 4) == 0 ||
               wcsncmp(resolved, L"\\??\\", 4) == 0) {
        normalized = resolved + 4;
    }
    char* utf8 = normalized ? narrow_utf8(normalized, "realpath") : NULL;
    int64_t result = utf8 ? copy_string_out(utf8, buf, cap, out_len, "realpath") : -1;
    if (normalized != resolved) free(normalized);
    free(resolved);
    free(utf8);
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
    if (dir->active && !FindClose(dir->find)) {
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

static int path_separator(char c) { return c == '/' || c == '\\'; }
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
    char* copy = malloc(length + 1);
    if (!copy) {
        set_error_detail("mkdir", "out of memory");
        return -1;
    }
    memcpy(copy, path, length + 1);
    while (length > 1 && path_separator(copy[length - 1])) copy[--length] = '\0';
    for (size_t end = 1; end <= length; ++end) {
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
