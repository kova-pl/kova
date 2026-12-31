#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "kova_pal_fs.h"
#include "kova/runtime/rt_internal.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER)
#define FS_THREAD_LOCAL __declspec(thread)
#else
#define FS_THREAD_LOCAL _Thread_local
#endif

const char *keel_pal_fs_empty(void) { return ""; }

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
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>
#if defined(__linux__)
#include <sys/syscall.h>
#elif defined(__APPLE__)
#include <sys/clonefile.h>
#endif

/* POSIX exchanges names. Windows also needs the exclusive staging handle. */
int keel_pal_fs_exchange_held(int64_t parent, int64_t held, char *stage, const char *target) {
    (void)held;
#if defined(__APPLE__)
    return renameatx_np((int)parent, stage, (int)parent, target, RENAME_SWAP)
        ? keel_pal_fs_errno() : KEEL_IO_OK;
#elif defined(__linux__) && defined(SYS_renameat2)
    return syscall(SYS_renameat2, (int)parent, stage, (int)parent, target, 2u /* RENAME_EXCHANGE */)
        ? keel_pal_fs_errno() : KEEL_IO_OK;
#else
    (void)parent; (void)stage; (void)target;
    return PAL_FS_UNSUPPORTED;
#endif
}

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
    int oflags = flags(mode);
    /* macOS APFS/VFS can transiently return ENOENT when threads race on non-exclusive O_CREAT. */
    int create_retries = ((mode & PAL_FS_CREATE) && !(mode & PAL_FS_EXCLUSIVE)) ? 2 : 0;
    for (;;) {
        fd = openat((int)parent, name, oflags, 0600);
        if (fd >= 0) return fd;
        if (errno == EINTR) continue;
        if (errno == ENOENT && create_retries > 0) {
            create_retries--;
            continue;
        }
        return -keel_pal_fs_errno();
    }
}
#if defined(__linux__)
int64_t keel_pal_fs_open_beneath(int64_t root, const char *relative, uint32_t mode) {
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
}
#endif
#if defined(__linux__)
// Frozen Linux UAPI struct statx layout (since 4.11; stx_mnt_id since 5.8).
// Using stx_mnt_id for confinement prevents false PermissionDenied on overlayfs,
// where directories have an anonymous overlay st_dev while regular files report
// their underlying upper/lower filesystem st_dev.
struct kova_statx_ts { int64_t tv_sec; uint32_t tv_nsec; int32_t pad; };
struct kova_statx {
    uint32_t stx_mask, stx_blksize;
    uint64_t stx_attributes;
    uint32_t stx_nlink, stx_uid, stx_gid;
    uint16_t stx_mode, pad0;
    uint64_t stx_ino, stx_size, stx_blocks, stx_attributes_mask;
    struct kova_statx_ts stx_atime, stx_btime, stx_ctime, stx_mtime;
    uint32_t stx_rdev_major, stx_rdev_minor, stx_dev_major, stx_dev_minor;
    uint64_t stx_mnt_id;
    uint32_t stx_dio_mem_align, stx_dio_offset_align;
    uint64_t spare[12];
};
static uint64_t kova_linux_mount_or_dev(int64_t fd, const char *name, uint64_t fallback_dev) {
#if defined(SYS_statx)
    struct kova_statx stx;
    memset(&stx, 0, sizeof(stx));
    int dirfd = !name ? (int)fd : (fd < 0 ? AT_FDCWD : (int)fd);
    const char *path = !name ? "" : name;
    int fl = AT_SYMLINK_NOFOLLOW | (!name ? 0x1000 /* AT_EMPTY_PATH */ : 0);
    if (syscall(SYS_statx, dirfd, path, fl, 0x1000U /* STATX_MNT_ID */, &stx) == 0 &&
        (stx.stx_mask & 0x1000U) != 0) {
        return stx.stx_mnt_id;
    }
#else
    (void)fd; (void)name;
#endif
    return fallback_dev;
}
#endif
int keel_pal_fs_stat(int64_t fd, const char *name, keel_pal_fs_info *out) {
    struct stat s;
    int status = !name ? fstat((int)fd, &s) : fd < 0 ? lstat(name, &s) :
        fstatat((int)fd, name, &s, AT_SYMLINK_NOFOLLOW);
    if (status) return keel_pal_fs_errno();
#if defined(__APPLE__)
    struct timespec mtime = s.st_mtimespec, ctime = s.st_ctimespec;
    uint64_t dev_id = (uint64_t)s.st_dev;
#elif defined(__linux__)
    struct timespec mtime = s.st_mtim, ctime = s.st_ctim;
    uint64_t dev_id = kova_linux_mount_or_dev(fd, name, (uint64_t)s.st_dev);
#else
    struct timespec mtime = s.st_mtim, ctime = s.st_ctim;
    uint64_t dev_id = (uint64_t)s.st_dev;
#endif
    *out = (keel_pal_fs_info){dev_id, s.st_ino, (uint64_t)s.st_size,
        (int64_t)((uint64_t)mtime.tv_sec * 1000000000 + mtime.tv_nsec),
        (int64_t)((uint64_t)ctime.tv_sec * 1000000000 + ctime.tv_nsec), s.st_mode,
        S_ISREG(s.st_mode) ? 1 : S_ISDIR(s.st_mode) ? 2 : S_ISLNK(s.st_mode) ? 3 : 0};
    return KEEL_IO_OK;
}
#if defined(__APPLE__)
int keel_pal_fs_getpath(int64_t fd, char path[1024]) {
    return fcntl((int)fd, F_GETPATH, path) ? keel_pal_fs_errno() : 0;
}
#endif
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
#if defined(__APPLE__)
int keel_pal_fs_clone(int64_t fd, int64_t parent, const char *name) {
    if (!fclonefileat((int)fd, (int)parent, name, CLONE_NOFOLLOW)) return 0;
    if (errno != EXDEV && errno != ENOTSUP && errno != EINVAL && errno != ENOSYS) return keel_pal_fs_errno();
    return PAL_FS_UNSUPPORTED;
}
#endif
uintptr_t keel_pal_fs_scan(int64_t file) {
    int fd = (int)keel_pal_fs_open_child(file, ".", PAL_FS_DIR);
    if (fd < 0) return 0;
    DIR *dir = fdopendir(fd);
    if (!dir) close(fd);
    return (uintptr_t)dir;
}
uintptr_t keel_pal_fs_scan_borrowed(int64_t file) {
    /* fdopendir takes ownership, so keep using a separate descriptor. */
    return keel_pal_fs_scan(file);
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
#else
#include <windows.h>
#include <winternl.h>

#define DIR_SHARE (FILE_SHARE_READ | FILE_SHARE_WRITE)
#define ALL_SHARE (DIR_SHARE | FILE_SHARE_DELETE)
#define HANDLE_OF(fd) ((HANDLE)(intptr_t)(fd))

typedef NTSTATUS (NTAPI *create_fn)(PHANDLE, ACCESS_MASK, POBJECT_ATTRIBUTES,
    PIO_STATUS_BLOCK, PLARGE_INTEGER, ULONG, ULONG, ULONG, ULONG, PVOID, ULONG);
typedef NTSTATUS (NTAPI *set_info_fn)(HANDLE, PIO_STATUS_BLOCK, PVOID, ULONG, ULONG);
typedef ULONG (NTAPI *dos_error_fn)(NTSTATUS);

static FARPROC nt_proc(const char *name) { return GetProcAddress(GetModuleHandleW(L"ntdll.dll"), name); }

static int win_error(DWORD error) {
    switch (error) {
        case ERROR_FILE_NOT_FOUND: case ERROR_PATH_NOT_FOUND: return KEEL_IO_NOT_FOUND;
        case ERROR_ACCESS_DENIED: case ERROR_CANT_ACCESS_FILE: case ERROR_SHARING_VIOLATION:
        case ERROR_DIRECTORY: return KEEL_IO_PERMISSION_DENIED;
        case ERROR_WRITE_PROTECT: return KEEL_IO_READ_ONLY;
        case ERROR_INVALID_NAME: case ERROR_FILENAME_EXCED_RANGE: return KEEL_IO_INVALID_PATH;
        case ERROR_ALREADY_EXISTS: case ERROR_FILE_EXISTS: return KEEL_IO_WOULD_BLOCK;
        default: return KEEL_IO_OTHER;
    }
}

int keel_pal_fs_errno(void) { return win_error(GetLastError()); }
static DWORD nt_error(NTSTATUS status) {
    FARPROC proc = nt_proc("RtlNtStatusToDosError");
    dos_error_fn convert;
    memcpy(&convert, &proc, sizeof(convert));
    return convert ? convert(status) : ERROR_INVALID_FUNCTION;
}

static DWORD set_info(HANDLE file, void *data, ULONG length, ULONG cls) {
    FARPROC proc = nt_proc("NtSetInformationFile");
    set_info_fn set;
    memcpy(&set, &proc, sizeof(set));
    if (!set) return ERROR_INVALID_FUNCTION;
    IO_STATUS_BLOCK io;
    NTSTATUS status = set(file, &io, data, length, cls);
    return status >= 0 ? ERROR_SUCCESS : nt_error(status);
}

static bool unsupported(DWORD error) {
    return error == ERROR_INVALID_PARAMETER || error == ERROR_INVALID_FUNCTION ||
           error == ERROR_NOT_SUPPORTED || error == ERROR_INVALID_LEVEL;
}

static int64_t open_host_path(const char *path, DWORD access) {
    int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, NULL, 0);
    if (!n) return -KEEL_IO_INVALID_PATH;
    wchar_t *wide = malloc((size_t)n * sizeof(*wide));
    if (!wide) return -KEEL_IO_OTHER;
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, wide, n)) {
        free(wide);
        return -KEEL_IO_INVALID_PATH;
    }
    HANDLE file = CreateFileW(wide, access, DIR_SHARE, NULL,
        OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    DWORD error = GetLastError();
    free(wide);
    return file == INVALID_HANDLE_VALUE ? -win_error(error) : (int64_t)(intptr_t)file;
}

int64_t keel_pal_fs_open_root(const char *path) {
    return open_host_path(path, FILE_TRAVERSE | FILE_READ_ATTRIBUTES);
}

static int64_t nt_child(int64_t parent, const char *name, uint32_t mode, ULONG disposition) {
    FARPROC proc = nt_proc("NtCreateFile");
    create_fn create;
    memcpy(&create, &proc, sizeof(create));
    if (!create) return -KEEL_IO_OTHER;
    wchar_t wide[256];
    int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, name, -1, wide, 256);
    if (!n) return -KEEL_IO_INVALID_PATH;
    UNICODE_STRING relative = {(USHORT)((n - 1) * sizeof(*wide)), (USHORT)(n * sizeof(*wide)), wide};
    // OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE. Each traversed directory is held
    // without FILE_SHARE_DELETE until the Kova walk finishes.
    OBJECT_ATTRIBUTES object = {.Length = sizeof(object), .RootDirectory = HANDLE_OF(parent),
        .ObjectName = &relative, .Attributes = 0x1040};
    ULONG sharing = (mode & (PAL_FS_DIR | PAL_FS_LOCK)) ? DIR_SHARE : ALL_SHARE;
    ACCESS_MASK access = SYNCHRONIZE | FILE_READ_ATTRIBUTES;
    if (mode & PAL_FS_READ) access |= (mode & PAL_FS_DIR) ? FILE_LIST_DIRECTORY : FILE_READ_DATA;
    if (mode & PAL_FS_DIR) access |= FILE_TRAVERSE;
    if (mode & PAL_FS_WRITE) access |= FILE_WRITE_DATA | FILE_APPEND_DATA;
    if (mode & (PAL_FS_EXCLUSIVE | PAL_FS_DELETE)) access |= DELETE | FILE_WRITE_ATTRIBUTES;
    if ((mode & PAL_FS_EXCLUSIVE) && !(mode & PAL_FS_DIR)) sharing = FILE_SHARE_READ;
    if (mode & PAL_FS_TOUCH) access |= FILE_WRITE_ATTRIBUTES;
    ULONG options = 0x00200020 | ((mode & PAL_FS_DIR) ? 1 : 0);
    HANDLE file;
    IO_STATUS_BLOCK io;
    NTSTATUS status = create(&file, access, &object, &io, NULL, FILE_ATTRIBUTE_NORMAL,
        sharing, disposition, options, NULL, 0);
    if ((ULONG)status == 0xC000050BUL) return -KEEL_IO_PERMISSION_DENIED;
    return status < 0 ? -win_error(nt_error(status)) : (int64_t)(intptr_t)file;
}

int64_t keel_pal_fs_open_child(int64_t parent, const char *name, uint32_t mode) {
    if (name[0] == '.' && name[1] == '\0') {
        // An empty NT relative name reopens the pinned directory itself. A stream
        // needs both FILE_READ_ATTRIBUTES for stat and FILE_LIST_DIRECTORY for scans.
        return nt_child(parent, "", PAL_FS_DIR | PAL_FS_READ, 1);
    }
    return nt_child(parent, name, mode, mode & PAL_FS_EXCLUSIVE ? 2 : mode & PAL_FS_CREATE ? 3 : 1);
}

int keel_pal_fs_close(int64_t fd) { return CloseHandle(HANDLE_OF(fd)) ? 0 : keel_pal_fs_errno(); }
int keel_pal_fs_mkdir(int64_t parent, const char *name) {
    int64_t file = nt_child(parent, name, PAL_FS_DIR, 2);
    return file < 0 ? (int)-file : keel_pal_fs_close(file);
}

int keel_pal_fs_stat(int64_t fd, const char *name, keel_pal_fs_info *out) {
    // As on POSIX, -1 selects a host pathname for lstat. Relative capability
    // lookups still go through NtCreateFile with the supplied directory handle.
    int64_t file = !name ? fd : fd == -1 ? open_host_path(name, FILE_READ_ATTRIBUTES)
                                         : nt_child(fd, name, PAL_FS_STAT, 1);
    if (file < 0) return (int)-file;
    BY_HANDLE_FILE_INFORMATION info;
    BOOL ok = GetFileInformationByHandle(HANDLE_OF(file), &info);
    int error = ok ? 0 : keel_pal_fs_errno();
    DWORD type = GetFileType(HANDLE_OF(file));
    if (name) CloseHandle(HANDLE_OF(file));
    if (!ok) return error;
    uint64_t modified = ((uint64_t)info.ftLastWriteTime.dwHighDateTime << 32) | info.ftLastWriteTime.dwLowDateTime;
    *out = (keel_pal_fs_info){info.dwVolumeSerialNumber,
        ((uint64_t)info.nFileIndexHigh << 32) | info.nFileIndexLow,
        ((uint64_t)info.nFileSizeHigh << 32) | info.nFileSizeLow,
        (int64_t)(modified - UINT64_C(116444736000000000)) * 100, 0,
        info.dwFileAttributes & FILE_ATTRIBUTE_READONLY ? 0444u : 0644u,
        info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT ? 3 :
        type != FILE_TYPE_DISK ? 0 : (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) ? 2 : 1};
    return 0;
}

int keel_pal_fs_unlink(int64_t opened, int64_t parent, const char *name, bool directory) {
    int64_t file = opened >= 0 ? opened : nt_child(parent, name, PAL_FS_DELETE, 1);
    if (file < 0) return (int)-file;
    // The pathname may have changed since the walk classified this entry.
    keel_pal_fs_info entry;
    int status = keel_pal_fs_stat(file, NULL, &entry);
    if (!status && (directory ? entry.kind != 2 : (entry.kind != 1 && (opened >= 0 || entry.kind != 3)))) status = KEEL_IO_INVALID_PATH;
    if (status) {
        if (opened < 0) CloseHandle(HANDLE_OF(file));
        return status;
    }
    ULONG flags = 1 | 2 | 16;
    DWORD error = set_info(HANDLE_OF(file), &flags, sizeof(flags), 64);
    if (unsupported(error)) {
        FILE_DISPOSITION_INFO info = {TRUE};
        error = SetFileInformationByHandle(HANDLE_OF(file), FileDispositionInfo, &info, sizeof(info))
            ? ERROR_SUCCESS : GetLastError();
    }
    if (opened < 0) CloseHandle(HANDLE_OF(file));
    return error ? win_error(error) : 0;
}

static int rename_child(int64_t file, int64_t source, const char *from, int64_t parent, const char *to, bool readonly, bool replace) {
    struct { ULONG mode; HANDLE parent; ULONG bytes; wchar_t name[256]; } info = {0};
    int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, to, -1, info.name, 256);
    if (!n) return KEEL_IO_INVALID_PATH;
    int64_t opened = file < 0 ? nt_child(source, from, PAL_FS_DELETE, 1) : file;
    if (opened < 0) return (int)-opened;
    info.bytes = (ULONG)((n - 1) * sizeof(*info.name));
    info.mode = replace ? 1 | 2 | (readonly ? 64 : 0) : 0;
    info.parent = file >= 0 && source == parent ? NULL : HANDLE_OF(parent);
    DWORD error = set_info(HANDLE_OF(opened), &info, sizeof(info), 65);
    if (!info.parent && (error == ERROR_BAD_PATHNAME || unsupported(error))) {
        info.parent = HANDLE_OF(parent);
        error = set_info(HANDLE_OF(opened), &info, sizeof(info), 65);
    }
    if (unsupported(error)) {
        info.mode = replace ? 1 : 0;
        error = set_info(HANDLE_OF(opened), &info, sizeof(info), 10);
    }
    if (file < 0) CloseHandle(HANDLE_OF(opened));
    return error ? win_error(error) : 0;
}

int keel_pal_fs_rename(int64_t file, int64_t source, const char *from, int64_t parent, const char *to, bool readonly) {
    return rename_child(file, source, from, parent, to, readonly, true);
}

int keel_pal_fs_restore_missing(int64_t parent, const char *backup, const char *target,
                                uint64_t device, uint64_t inode) {
    int64_t file = nt_child(parent, backup, PAL_FS_DELETE, 1);
    if (file < 0) return (int)-file;
    keel_pal_fs_info entry;
    int status = keel_pal_fs_stat(file, NULL, &entry);
    if (!status && (entry.device != device || entry.inode != inode)) status = KEEL_IO_WOULD_BLOCK;
    if (!status) status = rename_child(file, parent, backup, parent, target, false, false);
    CloseHandle(HANDLE_OF(file));
    return status;
}

/* ReplaceFileW needs absolute names. Resolve the pinned parent once and
 * keep the extended-length prefix, including for UNC directories. */
static int child_path(wchar_t *path, const wchar_t *parent, DWORD length, const char *name) {
    memcpy(path, parent, length * sizeof(*path));
    if (path[length - 1] != L'\\') path[length++] = L'\\';
    return MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, name, -1, path + length, 256)
        ? KEEL_IO_OK : KEEL_IO_INVALID_PATH;
}

int keel_pal_fs_exchange_held(int64_t parent, int64_t held, char *stage, const char *target) {
    uint64_t nonce[2];
    char backup[39];
    if (!keel_pal_fs_entropy(nonce, sizeof(nonce))) return KEEL_IO_OTHER;
    snprintf(backup, sizeof(backup), ".kfix-%016llx%016llx",
        (unsigned long long)nonce[0], (unsigned long long)nonce[1]);
    keel_pal_fs_info entry;
    int status = keel_pal_fs_stat(parent, backup, &entry);
    if (status != KEEL_IO_NOT_FOUND) return status ? status : KEEL_IO_WOULD_BLOCK;
    DWORD size = GetFinalPathNameByHandleW(HANDLE_OF(parent), NULL, 0, 0);
    if (!size) return keel_pal_fs_errno();
    size_t stride = (size_t)size + 256;
    wchar_t *dir = calloc(4 * stride, sizeof(*dir));
    if (!dir) return KEEL_IO_OTHER;
    wchar_t *live = dir + stride, *source = live + stride, *saved = source + stride;
    DWORD length = GetFinalPathNameByHandleW(HANDLE_OF(parent), dir, size, 0);
    status = !length || length >= size ? KEEL_IO_INVALID_PATH : KEEL_IO_OK;
    if (!status) status = child_path(live, dir, length, target);
    if (!status) status = child_path(source, dir, length, stage);
    if (!status) status = child_path(saved, dir, length, backup);
    if (!status) status = keel_pal_fs_stat(parent, target, &entry);
    if (!status && entry.kind != 1) status = KEEL_IO_INVALID_PATH;
    if (!status) status = keel_pal_fs_stat(parent, stage, &entry);
    if (!status && entry.kind != 1) status = KEEL_IO_INVALID_PATH;
    if (!status && held >= 0) {
        keel_pal_fs_info pinned;
        status = keel_pal_fs_stat(held, NULL, &pinned);
        if (!status && (entry.device != pinned.device || entry.inode != pinned.inode))
            status = KEEL_IO_WOULD_BLOCK;
    }
    if (!status) {
        if (held >= 0 && !CloseHandle(HANDLE_OF(held))) status = keel_pal_fs_errno();
        else if (!ReplaceFileW(live, source, saved, 0, NULL, NULL)) {
            DWORD error = GetLastError();
            /* With a backup name only error 1177 moves the original.
             * A failed immediate restore needs guarded rollback. */
            bool missing = error == ERROR_UNABLE_TO_MOVE_REPLACEMENT_2 &&
                           !MoveFileExW(saved, live, 0);
            if (held >= 0) {
                /* held was consumed. Remove only the same staging inode. */
                int64_t fd = nt_child(parent, stage, PAL_FS_DELETE, 1);
                if (fd >= 0) {
                    keel_pal_fs_info current;
                    if (!keel_pal_fs_stat(fd, NULL, &current) &&
                        current.device == entry.device && current.inode == entry.inode)
                        (void)keel_pal_fs_unlink(fd, parent, stage, false);
                    CloseHandle(HANDLE_OF(fd));
                }
                stage[0] = 0;
            }
            if (missing) memcpy(stage, backup, sizeof(backup));
            status = missing ? -win_error(error) : win_error(error);
        } else memcpy(stage, backup, sizeof(backup));
    }
    free(dir);
    return status;
}

int keel_pal_fs_sync(int64_t fd, int kind) {
    HANDLE file = kind < 2 ? HANDLE_OF(fd) : ReOpenFile(HANDLE_OF(fd), FILE_WRITE_DATA, DIR_SHARE, FILE_FLAG_BACKUP_SEMANTICS);
    if (file == INVALID_HANDLE_VALUE) return keel_pal_fs_errno();
    int status = FlushFileBuffers(file) ? 0 : keel_pal_fs_errno();
    if (kind >= 2) CloseHandle(file);
    return status;
}
int keel_pal_fs_append_mode(int64_t fd, bool append) { (void)fd; (void)append; return 0; }
int64_t keel_pal_fs_transfer(int64_t fd, int64_t offset, void *data, size_t size, int kind) {
    HANDLE file = HANDLE_OF(fd);
    // Synchronous handles still advance the shared file pointer. Supply the
    // offset in each request so no transfer depends on a preceding seek.
    if (kind != 2 && offset < 0) return -KEEL_IO_OTHER;
    uint64_t position = kind == 2 ? UINT64_MAX : (uint64_t)offset;
    OVERLAPPED ov = {0};
    ov.Offset = (DWORD)(position & UINT32_MAX);
    ov.OffsetHigh = (DWORD)(position >> 32);
    DWORD n;
    BOOL ok = kind == 0 ? ReadFile(file, data, (DWORD)size, &n, &ov)
        : WriteFile(file, data, (DWORD)size, &n, &ov);
    if (!ok) return GetLastError() == ERROR_HANDLE_EOF ? 0 : -keel_pal_fs_errno();
    return n;
}
int keel_pal_fs_truncate(int64_t fd) { return SetEndOfFile(HANDLE_OF(fd)) ? 0 : keel_pal_fs_errno(); }
int keel_pal_fs_chmod(int64_t fd, int mode) {
    FILE_BASIC_INFO info = {0};
    info.FileAttributes = mode & 0200 ? FILE_ATTRIBUTE_NORMAL : FILE_ATTRIBUTE_READONLY;
    return SetFileInformationByHandle(HANDLE_OF(fd), FileBasicInfo, &info, sizeof(info)) ? 0 : keel_pal_fs_errno();
}
bool keel_pal_fs_entropy(void *bytes, size_t size) {
    typedef BOOLEAN (WINAPI *random_fn)(PVOID, ULONG);
    HMODULE module = LoadLibraryExW(L"advapi32.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!module) return false;
    FARPROC proc = GetProcAddress(module, "SystemFunction036");
    random_fn random;
    memcpy(&random, &proc, sizeof(random));
    bool ok = random && random(bytes, (ULONG)size);
    FreeLibrary(module);
    return ok;
}

typedef struct {
    HANDLE file;
    FILE_INFO_BY_HANDLE_CLASS query;
    bool borrowed;
    size_t next;
    char name[1024];
    _Alignas(FILE_ID_BOTH_DIR_INFO) unsigned char data[16384];
} scan_t;

static uintptr_t start_scan(HANDLE file, bool borrowed) {
    if (file == INVALID_HANDLE_VALUE) return 0;
    scan_t *scan = calloc(1, sizeof(*scan));
    if (!scan) {
        if (!borrowed) CloseHandle(file);
        return 0;
    }
    scan->file = file;
    scan->borrowed = borrowed;
    scan->query = FileIdBothDirectoryRestartInfo;
    return (uintptr_t)scan;
}

uintptr_t keel_pal_fs_scan_borrowed(int64_t fd) {
    return start_scan(HANDLE_OF(fd), true);
}

uintptr_t keel_pal_fs_scan(int64_t fd) {
    HANDLE file = ReOpenFile(HANDLE_OF(fd), FILE_LIST_DIRECTORY, DIR_SHARE, FILE_FLAG_BACKUP_SEMANTICS);
    return start_scan(file, false);
}

const char *keel_pal_fs_scan_next(uintptr_t cursor, int *kind) {
    scan_t *scan = (scan_t*)cursor;
    if (!scan->next) {
        if (!GetFileInformationByHandleEx(scan->file, scan->query, scan->data, sizeof(scan->data))) {
            *kind = GetLastError() == ERROR_NO_MORE_FILES ? 0 : -keel_pal_fs_errno();
            return NULL;
        }
        scan->query = FileIdBothDirectoryInfo;
    }
    FILE_ID_BOTH_DIR_INFO *entry = (FILE_ID_BOTH_DIR_INFO*)(scan->data + scan->next);
    scan->next = entry->NextEntryOffset ? scan->next + entry->NextEntryOffset : 0;
    int n = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, entry->FileName,
        (int)(entry->FileNameLength / sizeof(wchar_t)), scan->name, sizeof(scan->name) - 1, NULL, NULL);
    if (!n) { *kind = -KEEL_IO_INVALID_PATH; return NULL; }
    scan->name[n] = '\0';
    *kind = entry->FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT ? 3 :
        entry->FileAttributes & FILE_ATTRIBUTE_DIRECTORY ? 2 : 1;
    return scan->name;
}

void keel_pal_fs_scan_close(uintptr_t cursor) {
    scan_t *scan = (scan_t*)cursor;
    if (!scan->borrowed) CloseHandle(scan->file);
    free(scan);
}
int keel_pal_fs_lock(int64_t fd, int kind) {
    OVERLAPPED range = {0};
    if (kind == 2) range.OffsetHigh = 0x40000000;
    DWORD flags = LOCKFILE_FAIL_IMMEDIATELY | (kind ? LOCKFILE_EXCLUSIVE_LOCK : 0);
    return LockFileEx(HANDLE_OF(fd), flags, 0, kind == 2 ? 1 : MAXDWORD, kind == 2 ? 0 : MAXDWORD, &range)
        ? 0 : keel_pal_fs_errno();
}
int keel_pal_fs_touch(int64_t fd) {
    FILETIME now;
    GetSystemTimeAsFileTime(&now);
    return SetFileTime(HANDLE_OF(fd), NULL, NULL, &now) ? 0 : keel_pal_fs_errno();
}
int64_t keel_pal_fs_available(int64_t fd) {
    wchar_t path[32768];
    DWORD n = GetFinalPathNameByHandleW(HANDLE_OF(fd), path, 32768, FILE_NAME_NORMALIZED);
    ULARGE_INTEGER size;
    if (!n || n >= 32768 || !GetDiskFreeSpaceExW(path, &size, NULL, NULL)) return -1;
    return size.QuadPart > INT64_MAX ? INT64_MAX : (int64_t)size.QuadPart;
}
#endif

keel_pal_fs_info keel_pal_fs_info_at(int64_t fd, const char *name) {
    keel_pal_fs_info info = {0};
    int status = keel_pal_fs_stat(fd, name, &info);
    if (status) info.kind = -status;
    return info;
}
