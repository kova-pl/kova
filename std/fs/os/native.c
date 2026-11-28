#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#if defined(__linux__)
#include <linux/openat2.h>
#include <sys/syscall.h>
#elif defined(__APPLE__)
#include <sys/attr.h>
#include <sys/mount.h>
#include <sys/vnode.h>
#include <sys/param.h>
#endif

// Values shared with entry_kind in os.keel.
enum { ENTRY_FILE = 1, ENTRY_DIRECTORY, ENTRY_SYMLINK, ENTRY_OTHER };

struct backend {
    int64_t id;
    struct backend *next;
};

// Hold the lock throughout an operation. Copies can check liveness without
// dereferencing freed state, and destruction waits for in-flight operations.
static pthread_mutex_t backend_lock = PTHREAD_MUTEX_INITIALIZER;
static struct backend *backends;
static int64_t last_id;

int64_t keel_confined_fs_token(void) {
    return last_id == INT64_MAX ? 0 : ++last_id;
}

int64_t keel_confined_fs_register(void) {
    struct backend *entry = malloc(sizeof(*entry));
    if (!entry) return 0;

    pthread_mutex_lock(&backend_lock);
    int64_t id = keel_confined_fs_token();
    if (id) {
        entry->id = id;
        entry->next = backends;
        backends = entry;
    }
    pthread_mutex_unlock(&backend_lock);

    if (!id) free(entry);
    return id;
}

bool keel_confined_fs_enter(int64_t id) {
    pthread_mutex_lock(&backend_lock);
    for (const struct backend *entry = backends; entry; entry = entry->next) {
        if (entry->id == id) return true;
    }
    pthread_mutex_unlock(&backend_lock);
    return false;
}

void keel_confined_fs_leave(void) {
    pthread_mutex_unlock(&backend_lock);
}

void keel_confined_fs_retire(int64_t id) {
    struct backend **entry = &backends;
    while ((*entry)->id != id) entry = &(*entry)->next;
    struct backend *retired = *entry;
    *entry = retired->next;
    free(retired);
}

static int fail(int error) {
    errno = error;
    return -1;
}

static int close_failed(int fd, int error) {
    close(fd);
    return fail(error);
}

static int kind(mode_t mode) {
    if (S_ISREG(mode)) return ENTRY_FILE;
    if (S_ISDIR(mode)) return ENTRY_DIRECTORY;
    if (S_ISLNK(mode)) return ENTRY_SYMLINK;
    return ENTRY_OTHER;
}

static bool nested(const char *path) {
    return strchr(path, '/') != NULL;
}

#if defined(__APPLE__)
static int verify_beneath(int root, const char *actual) {
    char base[MAXPATHLEN];
    if (fcntl(root, F_GETPATH, base) < 0) return -1;
    size_t len = strlen(base);
    if (len == 0 || strncmp(base, actual, len) != 0 ||
        (base[len - 1] != '/' && actual[len] != '/'))
        return fail(ENOTCAPABLE);
    return 0;
}

static int verify_path(int root, int fd, const char *path) {
    struct statfs root_fs, file_fs;
    if (fstatfs(root, &root_fs) < 0 || fstatfs(fd, &file_fs) < 0) return -1;
    if (memcmp(&root_fs.f_fsid, &file_fs.f_fsid, sizeof(root_fs.f_fsid)) != 0)
        return fail(EXDEV);

    if (nested(path)) {
        // Darwin's beneath flag guards traversal via links and dot-dot.
        // Also check where the resolved vnode lives after a concurrent move.
        char actual[MAXPATHLEN];
        if (fcntl(fd, F_GETPATH, actual) < 0) return -1;
        return verify_beneath(root, actual);
    }
    return 0;
}
#endif

static int resolve(int root, const char *path, int flags) {
    int fd;
    do {
#if defined(__linux__)
        const struct open_how how = {
            .flags = (uint64_t)flags,
            .mode = flags & O_CREAT ? 0600 : 0,
            .resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV,
        };
        fd = (int)syscall(SYS_openat2, root, path, &how, sizeof(how));
#elif defined(__APPLE__)
        fd = openat(root, path, flags | O_RESOLVE_BENEATH | O_NOFOLLOW_ANY, 0600);
#endif
    } while (fd < 0 && errno == EINTR);

#if defined(__APPLE__)
    if (fd >= 0 && verify_path(root, fd, path) < 0) return close_failed(fd, errno);
#endif
    return fd;
}

struct entry_info {
    int kind;
    uint64_t size;
};

static int path_info(int root, const char *path, struct entry_info *entry) {
    struct stat info;
#if defined(__linux__)
    int fd = resolve(root, path, O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return -1;
    if (fstat(fd, &info) < 0) return close_failed(fd, errno);
    close(fd);
#elif defined(__APPLE__)
    struct stat root_info;
    if (fstat(root, &root_info) < 0) return -1;
    if (nested(path)) {
        // Fetch the resolved vnode's path and attributes in the same lookup,
        // even if the caller lacks permission to read the file's contents.
        struct attrlist attributes = {
            .bitmapcount = ATTR_BIT_MAP_COUNT,
            .commonattr = ATTR_CMN_RETURNED_ATTRS | ATTR_CMN_DEVID | ATTR_CMN_OBJTYPE | ATTR_CMN_FULLPATH,
            .fileattr = ATTR_FILE_DATALENGTH,
        };
        struct {
            uint32_t length;
            attribute_set_t returned;
            dev_t device;
            fsobj_type_t type;
            attrreference_t fullpath;
            off_t datalen;
            char strings[MAXPATHLEN];
        } result = {0};
        uint64_t options = FSOPT_NOFOLLOW_ANY | FSOPT_RESOLVE_BENEATH | FSOPT_PACK_INVAL_ATTRS;
        if (getattrlistat(root, path, &attributes, &result, sizeof(result), options) < 0) return -1;

        attrgroup_t required = ATTR_CMN_DEVID | ATTR_CMN_OBJTYPE | ATTR_CMN_FULLPATH;
        if ((result.returned.commonattr & required) != required) return fail(ENOTSUP);
        if (result.device != root_info.st_dev) return fail(EXDEV);
        int64_t offset = (int64_t)((char *)&result.fullpath - (char *)&result) + result.fullpath.attr_dataoffset;
        uint32_t length = result.fullpath.attr_length;
        if (offset < 0 || offset >= (int64_t)sizeof(result) ||
            length == 0 || length > sizeof(result) - (size_t)offset)
            return fail(EIO);
        const char *actual = (char *)&result + offset;
        if (actual[length - 1] != '\0') return fail(EIO);
        if (verify_beneath(root, actual) < 0) return -1;
        switch (result.type) {
        case VREG:
            if (!(result.returned.fileattr & ATTR_FILE_DATALENGTH)) return fail(ENOTSUP);
            *entry = (struct entry_info){ENTRY_FILE, (uint64_t)result.datalen};
            return 0;
        case VDIR: *entry = (struct entry_info){ENTRY_DIRECTORY, 0}; return 0;
        case VLNK: *entry = (struct entry_info){ENTRY_SYMLINK, 0}; return 0;
        default: *entry = (struct entry_info){ENTRY_OTHER, 0}; return 0;
        }
    }

    int flags = AT_SYMLINK_NOFOLLOW | AT_SYMLINK_NOFOLLOW_ANY | AT_RESOLVE_BENEATH;
    if (fstatat(root, path, &info, flags) < 0) return -1;
    if (info.st_dev != root_info.st_dev) return fail(EXDEV);
#endif
    *entry = (struct entry_info){kind(info.st_mode), S_ISREG(info.st_mode) ? (uint64_t)info.st_size : 0};
    return 0;
}

int32_t keel_confined_fs_root(const char *root) {
    int fd;
    do { fd = open(root, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC); }
    while (fd < 0 && errno == EINTR);
    if (fd < 0) return -1;

    // Verify that the kernel accepts the required resolution flags.
    int probe = resolve(fd, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (probe < 0) return close_failed(fd, errno == EINVAL ? ENOTSUP : errno);
    close(probe);
    return fd;
}

int32_t keel_confined_fs_open_dir(int32_t root, const char *path) {
    return resolve(root, path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
}

int64_t keel_confined_fs_read_at(int32_t fd, uint8_t *data, int64_t count, int64_t offset) {
    ssize_t received;
    do { received = pread(fd, data, (size_t)count, offset); }
    while (received < 0 && errno == EINTR);
    return received;
}

int64_t keel_confined_fs_write_at(int32_t fd, const uint8_t *data, int64_t count, int64_t offset) {
    int64_t written = 0;
    while (written < count) {
        ssize_t result = pwrite(fd, data + written, (size_t)(count - written), offset + written);
        if (result < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (result == 0) return fail(EIO);
        written += result;
    }
    return written;
}

int64_t keel_confined_fs_file_size(int32_t fd) {
    struct stat info;
    if (fstat(fd, &info) < 0) return -1;
    return info.st_size;
}

int32_t keel_confined_fs_metadata(int32_t root, const char *path, uint8_t *size) {
    struct entry_info entry;
    if (path_info(root, path, &entry) < 0) return -1;
    memcpy(size, &entry.size, sizeof(entry.size));
    return entry.kind;
}

int32_t keel_confined_fs_open_file(int32_t root, const char *path, bool read,
                                  bool write, bool create, bool exclusive, bool truncate) {
    struct entry_info entry;
    if (path_info(root, path, &entry) == 0) {
        if (entry.kind == ENTRY_SYMLINK) return fail(ELOOP);
        if (entry.kind != ENTRY_FILE) return fail(EISDIR);
        if (exclusive) return fail(EEXIST);
        // Nested opens of existing entries use lookup only, even when
        // create was requested. Disappearance is handled by the open.
        if (nested(path)) create = false;
    } else if (!create || errno != ENOENT) {
        return -1;
    } else if (nested(path)) {
        return fail(ENOTSUP);
    }

    int flags = read ? (write ? O_RDWR : O_RDONLY) : O_WRONLY;
    flags |= O_CLOEXEC | O_NONBLOCK | O_NOCTTY;
    if (create) flags |= O_CREAT;
    if (exclusive) flags |= O_EXCL;

    int fd = resolve(root, path, flags);
    if (fd < 0) return -1;
    struct stat info;
    if (fstat(fd, &info) < 0) return close_failed(fd, errno);
    if (!S_ISREG(info.st_mode)) return close_failed(fd, EISDIR);
    if (truncate && ftruncate(fd, 0) < 0) return close_failed(fd, errno);
    return fd;
}

// These system calls lack a portable way to pin nested parent ancestry.
// Single-component names resolve directly in the capability's root.
int32_t keel_confined_fs_create_dir(int32_t root, const char *path) {
    struct entry_info entry;
    if (path_info(root, path, &entry) == 0) return fail(entry.kind == ENTRY_SYMLINK ? ELOOP : EEXIST);
    if (errno != ENOENT) return -1;
    if (nested(path)) return fail(ENOTSUP);
    return mkdirat(root, path, 0700);
}

int32_t keel_confined_fs_remove(int32_t root, const char *path, bool directory) {
    struct entry_info entry;
    if (path_info(root, path, &entry) < 0) return -1;
    if (entry.kind == ENTRY_SYMLINK) return fail(ELOOP);
    if (entry.kind != (directory ? ENTRY_DIRECTORY : ENTRY_FILE))
        return fail(directory ? ENOTDIR : EISDIR);
    // AT_REMOVEDIR checks the type at the mutation. There is no equivalent
    // regular-file-only unlink flag on these targets.
    if (!directory || nested(path)) return fail(ENOTSUP);
    return unlinkat(root, path, AT_REMOVEDIR);
}

int32_t keel_confined_fs_rename(int32_t root, const char *from, const char *to) {
    struct entry_info entry;
    if (path_info(root, from, &entry) < 0) return -1;
    if (entry.kind == ENTRY_SYMLINK) return fail(ELOOP);
    if (entry.kind != ENTRY_FILE && entry.kind != ENTRY_DIRECTORY) return fail(EISDIR);
    if (path_info(root, to, &entry) == 0) return fail(entry.kind == ENTRY_SYMLINK ? ELOOP : EEXIST);
    if (errno != ENOENT) return -1;
    if (nested(from) || nested(to)) return fail(ENOTSUP);
#if defined(__linux__)
    int status = (int)syscall(SYS_renameat2, root, from, root, to, RENAME_NOREPLACE);
#elif defined(__APPLE__)
    int status = renameatx_np(root, from, root, to, RENAME_EXCL | RENAME_NOFOLLOW_ANY | RENAME_RESOLVE_BENEATH);
#endif
    return status < 0 && errno == EINVAL ? fail(ENOTSUP) : status;
}

int32_t keel_confined_fs_sync_dir(int32_t fd) {
    if (fsync(fd) == 0) return 0;
    if (errno == EINVAL || errno == ENOTSUP || errno == EOPNOTSUPP || errno == EROFS)
        return fail(ENOTSUP);
    return -1;
}

int64_t keel_confined_fs_dir_stream(int32_t dir) {
    int fd = openat(dir, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) return 0;
    DIR *stream = fdopendir(fd);
    if (!stream) close_failed(fd, errno);
    return (intptr_t)stream;
}

int64_t keel_confined_fs_next(int64_t stream) {
    errno = 0;
    return (intptr_t)readdir((DIR *)(intptr_t)stream);
}

void keel_confined_fs_end(int64_t stream) {
    closedir((DIR *)(intptr_t)stream);
}

int64_t keel_confined_fs_entry_name(int64_t address) {
    const struct dirent *entry = (const struct dirent *)(intptr_t)address;
    return (intptr_t)entry->d_name;
}

int64_t keel_confined_fs_entry_name_len(int64_t address) {
    const struct dirent *entry = (const struct dirent *)(intptr_t)address;
    return (int64_t)strlen(entry->d_name);
}

int32_t keel_confined_fs_entry_kind(int64_t stream, int64_t address) {
    const struct dirent *entry = (const struct dirent *)(intptr_t)address;
    switch (entry->d_type) {
    case DT_REG: return ENTRY_FILE;
    case DT_DIR: return ENTRY_DIRECTORY;
    case DT_LNK: return ENTRY_SYMLINK;
    case DT_UNKNOWN: {
        struct stat info;
        int fd = dirfd((DIR *)(intptr_t)stream);
        if (fd < 0 || fstatat(fd, entry->d_name, &info, AT_SYMLINK_NOFOLLOW) < 0) return -1;
        return kind(info.st_mode);
    }
    default: return ENTRY_OTHER;
    }
}
