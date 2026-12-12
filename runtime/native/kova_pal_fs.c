#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "kova_pal_fs.h"
#include "keel/runtime/rt_internal.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER)
#define FS_THREAD_LOCAL __declspec(thread)
#else
#define FS_THREAD_LOCAL _Thread_local
#endif

/* Function pointers cannot appear in Kova C-ABI aggregate signatures. */
uintptr_t *keel_pal_fs_callback_slot(void) {
    static FS_THREAD_LOCAL uintptr_t slot;
    return &slot;
}

static keel_wait_gate_t registry_gate;
uint64_t *keel_pal_fs_registry_lock(void) {
    static uint64_t registry[2];
    keel_wait_gate_lock(&registry_gate);
    return registry;
}
void keel_pal_fs_registry_unlock(void) { keel_wait_gate_unlock(&registry_gate); }

#if !defined(_WIN32)
#include <dirent.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>
#if defined(__linux__)
#include <sys/syscall.h>
#elif defined(__APPLE__)
#include <sys/clonefile.h>
#endif

int keel_pal_fs_errno(void) {
    switch (errno) {
        case ENOENT: return KEEL_IO_NOT_FOUND;
        case EACCES: case EPERM: case ELOOP: case EXDEV: case ENOTDIR:
            return KEEL_IO_PERMISSION_DENIED;
        case EROFS: return KEEL_IO_READ_ONLY;
        case ENAMETOOLONG: return KEEL_IO_INVALID_PATH;
        case EISDIR: return PAL_FS_NOT_FILE;
        case EEXIST: return KEEL_IO_WOULD_BLOCK;
        case ENOSYS: return PAL_FS_UNSUPPORTED;
        default: return KEEL_IO_OTHER;
    }
}
static int flags(uint32_t mode) {
    int result = O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK | O_NOCTTY;
    result |= (mode & PAL_FS_WRITE) ? ((mode & PAL_FS_READ) ? O_RDWR : O_WRONLY) : O_RDONLY;
    if (mode & PAL_FS_DIR) result |= O_DIRECTORY;
    if (mode & PAL_FS_CREATE) result |= O_CREAT;
    if (mode & PAL_FS_EXCLUSIVE) result |= O_EXCL;
    return result;
}
int64_t keel_pal_fs_open_root(const char *path) {
    int fd;
    do { fd = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC); }
    while (fd < 0 && errno == EINTR);
    return fd < 0 ? -keel_pal_fs_errno() : fd;
}
int64_t keel_pal_fs_open_child(int64_t parent, const char *name, uint32_t mode) {
    int fd;
    do { fd = openat((int)parent, name, flags(mode), 0600); } while (fd < 0 && errno == EINTR);
    return fd < 0 ? -keel_pal_fs_errno() : fd;
}
int64_t keel_pal_fs_open_beneath(int64_t root, const char *relative, uint32_t mode) {
#if defined(__linux__)
#ifndef SYS_openat2
#define SYS_openat2 437
#endif
    // RESOLVE_NO_XDEV | RESOLVE_NO_SYMLINKS | RESOLVE_BENEATH.
    uint64_t how[] = {(uint64_t)flags(mode), (mode & PAL_FS_CREATE) ? 0600 : 0, 0x01 | 0x04 | 0x08};
    int fd;
    do { fd = (int)syscall(SYS_openat2, (int)root, relative, how, sizeof(how)); }
    while (fd < 0 && errno == EINTR);
    if (fd < 0 && errno == EAGAIN) return -KEEL_IO_PERMISSION_DENIED;
    return fd < 0 ? -keel_pal_fs_errno() : fd;
#else
    (void)root; (void)relative; (void)mode;
    return -PAL_FS_UNSUPPORTED;
#endif
}
int keel_pal_fs_stat(int64_t fd, const char *name, keel_pal_fs_info *out) {
    struct stat s;
    int status = !name ? fstat((int)fd, &s) : fd < 0 ? lstat(name, &s) :
        fstatat((int)fd, name, &s, AT_SYMLINK_NOFOLLOW);
    if (status) return keel_pal_fs_errno();
#if defined(__APPLE__)
    struct timespec mtime = s.st_mtimespec, ctime = s.st_ctimespec;
#else
    struct timespec mtime = s.st_mtim, ctime = s.st_ctim;
#endif
    *out = (keel_pal_fs_info){s.st_dev, s.st_ino, (uint64_t)s.st_size,
        (int64_t)((uint64_t)mtime.tv_sec * 1000000000 + mtime.tv_nsec),
        (int64_t)((uint64_t)ctime.tv_sec * 1000000000 + ctime.tv_nsec), s.st_mode,
        S_ISREG(s.st_mode) ? 1 : S_ISDIR(s.st_mode) ? 2 : S_ISLNK(s.st_mode) ? 3 : 0};
    return KEEL_IO_OK;
}
int keel_pal_fs_close(int64_t fd) { return close((int)fd) ? keel_pal_fs_errno() : 0; }
int keel_pal_fs_getpath(int64_t fd, char path[1024]) {
#if defined(__APPLE__)
    return fcntl((int)fd, F_GETPATH, path) ? keel_pal_fs_errno() : 0;
#else
    (void)fd; (void)path; return PAL_FS_UNSUPPORTED;
#endif
}
bool keel_pal_fs_path_beneath(int64_t fd, const char *root) {
    char path[1024];
    size_t prefix = strlen(root);
    return !keel_pal_fs_getpath(fd, path) && strncmp(path, root, prefix) == 0 &&
        (!path[prefix] || path[prefix] == '/' || root[prefix - 1] == '/');
}
int keel_pal_fs_sync(int64_t fd, int kind) {
    int result;
#if defined(__linux__)
    do { result = kind == 1 ? fdatasync((int)fd) : fsync((int)fd); } while (result && errno == EINTR);
#else
    do { result = fsync((int)fd); } while (result && errno == EINTR);
#if defined(__APPLE__)
    if (!result && kind == 3) {
        do { result = fcntl((int)fd, F_FULLFSYNC); } while (result && errno == EINTR);
    }
#endif
#endif
    return result ? keel_pal_fs_errno() : 0;
}
int keel_pal_fs_append_mode(int64_t fd, bool append) {
    int current, result;
    do { current = fcntl((int)fd, F_GETFL); } while (current < 0 && errno == EINTR);
    if (current < 0) return keel_pal_fs_errno();
    int desired = append ? current | O_APPEND : current & ~O_APPEND;
    if (current == desired) return 0;
    do { result = fcntl((int)fd, F_SETFL, desired); } while (result && errno == EINTR);
    return result ? keel_pal_fs_errno() : 0;
}
int keel_pal_fs_clone(int64_t fd, int64_t parent, const char *name) {
#if defined(__APPLE__)
    if (!fclonefileat((int)fd, (int)parent, name, CLONE_NOFOLLOW)) return 0;
    if (errno != EXDEV && errno != ENOTSUP && errno != EINVAL && errno != ENOSYS) return keel_pal_fs_errno();
#else
    (void)fd; (void)parent; (void)name;
#endif
    return PAL_FS_UNSUPPORTED;
}
int keel_pal_fs_mkdir(int64_t parent, const char *name) {
    return mkdirat((int)parent, name, 0700) ? keel_pal_fs_errno() : 0;
}
int keel_pal_fs_unlink(int64_t parent, const char *name, bool directory) {
    return unlinkat((int)parent, name, directory ? AT_REMOVEDIR : 0) ? keel_pal_fs_errno() : 0;
}
int keel_pal_fs_rename(int64_t file, int64_t source, const char *from,
                       int64_t parent, const char *to, bool readonly) {
    (void)file; (void)readonly;
    return renameat((int)source, from, (int)parent, to) ? keel_pal_fs_errno() : 0;
}
int64_t keel_pal_fs_transfer(int64_t file, int64_t offset, void *data, size_t size, int kind) {
    ssize_t n;
    do {
        n = kind == 0 ? pread((int)file, data, size, offset) :
            kind == 1 ? pwrite((int)file, data, size, offset) : write((int)file, data, size);
    } while (n < 0 && errno == EINTR);
    return n < 0 ? -keel_pal_fs_errno() : n;
}
int keel_pal_fs_truncate(int64_t fd) {
    int result;
    do { result = ftruncate((int)fd, 0); } while (result && errno == EINTR);
    return result ? keel_pal_fs_errno() : 0;
}
int keel_pal_fs_chmod(int64_t fd, int mode) { return fchmod((int)fd, mode) ? keel_pal_fs_errno() : 0; }
bool keel_pal_fs_entropy(void *bytes, size_t size) {
#if defined(__APPLE__)
    arc4random_buf(bytes, size);
    return true;
#else
    return getentropy(bytes, size) == 0;
#endif
}
uintptr_t keel_pal_fs_scan(int64_t file) {
    int fd = (int)keel_pal_fs_open_child(file, ".", PAL_FS_DIR);
    if (fd < 0) return 0;
    DIR *dir = fdopendir(fd);
    if (!dir) close(fd);
    return (uintptr_t)dir;
}
const char *keel_pal_fs_scan_next(uintptr_t cursor, int *kind) {
    errno = 0;
    DIR *dir = (DIR*)cursor;
    struct dirent *entry = readdir(dir);
    if (!entry) { *kind = errno ? -keel_pal_fs_errno() : 0; return NULL; }
    *kind = entry->d_type == DT_REG ? 1 : entry->d_type == DT_DIR ? 2 : entry->d_type == DT_LNK ? 3 : 0;
    if (entry->d_type == DT_UNKNOWN) {
        keel_pal_fs_info info;
        if (!keel_pal_fs_stat(dirfd(dir), entry->d_name, &info)) *kind = info.kind;
    }
    return entry->d_name;
}
void keel_pal_fs_scan_close(uintptr_t cursor) { closedir((DIR*)cursor); }
int keel_pal_fs_lock(int64_t fd, int kind) {
    return flock((int)fd, LOCK_NB | (kind ? LOCK_EX : LOCK_SH)) ? keel_pal_fs_errno() : 0;
}
int keel_pal_fs_touch(int64_t fd) {
    struct timespec times[] = {{0, UTIME_OMIT}, {0, UTIME_NOW}};
    return futimens((int)fd, times) ? keel_pal_fs_errno() : 0;
}
int64_t keel_pal_fs_available(int64_t fd) {
    struct statvfs s;
    if (fstatvfs((int)fd, &s)) return -1;
    uint64_t block = s.f_frsize ? s.f_frsize : s.f_bsize;
    return block && s.f_bavail > INT64_MAX / block ? INT64_MAX : (int64_t)(s.f_bavail * block);
}
#endif

keel_pal_fs_info keel_pal_fs_info_at(int64_t fd, const char *name) {
    keel_pal_fs_info info = {0};
    int status = keel_pal_fs_stat(fd, name, &info);
    if (status) info.kind = -status;
    return info;
}
