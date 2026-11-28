#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#if defined(__linux__)
#include <linux/fs.h>
#include <linux/magic.h>
#include <linux/openat2.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <sys/vfs.h>
#elif defined(__APPLE__)
#include <sys/acl.h>
#include <sys/attr.h>
#include <sys/clonefile.h>
#include <sys/mount.h>
#include <sys/vnode.h>
#include <sys/param.h>
#endif

// Values shared with entry_kind in os.keel.
enum { ENTRY_FILE = 1, ENTRY_DIRECTORY, ENTRY_SYMLINK, ENTRY_OTHER };

// The token carries its kind even after the slot is reused by another kind.
enum {
    SLOT_BITS = 16,
    GENERATION_BITS = 26,
    KIND_SHIFT = SLOT_BITS,
    GENERATION_SHIFT = KIND_SHIFT + 1,
    BACKEND_SHIFT = GENERATION_SHIFT + GENERATION_BITS,
    SLOT_COUNT = 1U << SLOT_BITS,
};
static const uint32_t max_generation = (1U << GENERATION_BITS) - 1;
static const int64_t max_backend_id = INT64_MAX >> BACKEND_SHIFT;

struct handle {
    int fd;
    uint32_t generation;
    uint32_t next_free;
    bool directory;
    bool readable;
    bool writable;
};

struct backend {
    int64_t id;
    struct backend *next;
    struct handle *handles;
    uint32_t len;
    uint32_t capacity;
    uint32_t free_head;
};

// The registry lets copies check liveness before touching backend state.
// The operation may use the record until it releases this lock.
static pthread_mutex_t backend_lock = PTHREAD_MUTEX_INITIALIZER;
static struct backend *backends;
static int64_t last_id;

int64_t keel_confined_fs_register(void) {
    struct backend *entry = calloc(1, sizeof(*entry));
    if (!entry) return 0;
    entry->free_head = SLOT_COUNT;

    pthread_mutex_lock(&backend_lock);
    if (last_id == max_backend_id) {
        pthread_mutex_unlock(&backend_lock);
        free(entry);
        return 0;
    }
    int64_t id = ++last_id;
    entry->id = id;
    entry->next = backends;
    backends = entry;
    pthread_mutex_unlock(&backend_lock);
    return id;
}

int64_t keel_confined_fs_enter(int64_t id) {
    pthread_mutex_lock(&backend_lock);
    for (struct backend *entry = backends; entry; entry = entry->next) {
        if (entry->id == id) return (intptr_t)entry;
    }
    pthread_mutex_unlock(&backend_lock);
    return 0;
}

void keel_confined_fs_leave(void) {
    pthread_mutex_unlock(&backend_lock);
}

void keel_confined_fs_retire(int64_t id) {
    struct backend **entry = &backends;
    while ((*entry)->id != id) entry = &(*entry)->next;
    struct backend *retired = *entry;
    *entry = retired->next;
    for (uint32_t i = 0; i < retired->len; ++i) {
        if (retired->handles[i].fd >= 0) close(retired->handles[i].fd);
    }
    free(retired->handles);
    free(retired);
}

static int fail(int error) {
    errno = error;
    return -1;
}

// Make space before any OS open that can create or truncate a file.
static bool reserve_handle(struct backend *backend) {
    if (backend->free_head != SLOT_COUNT) return true;
    if (backend->len == SLOT_COUNT) return false;
    if (backend->len < backend->capacity) return true;

    uint32_t capacity = backend->capacity ? backend->capacity * 2 : 8;
    struct handle *handles = realloc(backend->handles, capacity * sizeof(*handles));
    if (!handles) return false;
    backend->handles = handles;
    backend->capacity = capacity;
    return true;
}

static int64_t install_handle(struct backend *backend, int fd, bool directory,
                              bool readable, bool writable) {
    uint32_t index = backend->free_head;
    uint32_t generation = 1;
    if (index == SLOT_COUNT) {
        index = backend->len++;
    } else {
        struct handle *previous = &backend->handles[index];
        backend->free_head = previous->next_free;
        generation = previous->generation + 1;
    }
    backend->handles[index] = (struct handle){
        .fd = fd, .generation = generation, .directory = directory,
        .readable = readable, .writable = writable,
    };
    return (backend->id << BACKEND_SHIFT) | ((int64_t)generation << GENERATION_SHIFT) |
           ((int64_t)directory << KIND_SHIFT) | index;
}

static struct handle *find_handle(struct backend *backend, int64_t token, bool directory) {
    if (token > 0 && (token >> BACKEND_SHIFT) == backend->id &&
        ((token >> KIND_SHIFT) & 1) == directory) {
        uint32_t index = (uint32_t)token & (SLOT_COUNT - 1);
        uint32_t generation = (uint32_t)(token >> GENERATION_SHIFT) & max_generation;
        if (index < backend->len && generation != 0) {
            struct handle *handle = &backend->handles[index];
            if (generation < handle->generation ||
                (generation == handle->generation && handle->directory == directory)) {
                if (generation == handle->generation && handle->fd >= 0) return handle;
                errno = EBADF;
                return NULL;
            }
        }
    }
    errno = EINVAL;
    return NULL;
}

int32_t keel_confined_fs_get_handle(int64_t address, int64_t token, bool directory,
                                    bool read, bool write) {
    struct backend *backend = (struct backend *)(intptr_t)address;
    struct handle *handle = find_handle(backend, token, directory);
    if (!handle) return -1;
    if ((read && !handle->readable) || (write && !handle->writable)) return fail(EACCES);
    return handle->fd;
}

int32_t keel_confined_fs_close_handle(int64_t address, int64_t token, bool directory) {
    struct backend *backend = (struct backend *)(intptr_t)address;
    struct handle *handle = find_handle(backend, token, directory);
    if (!handle) return errno == EBADF ? 0 : -1;
    close(handle->fd);
    handle->fd = -1;
    // Retire slots whose generations would wrap on reuse.
    if (handle->generation < max_generation) {
        handle->next_free = backend->free_head;
        backend->free_head = (uint32_t)(handle - backend->handles);
    }
    return 0;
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

// 0: bytewise, 1: ASCII-only sensitive, 2: ASCII-only insensitive.
static int name_mode(int dir) {
    struct statfs fs;
    if (fstatfs(dir, &fs) < 0) return -1;
#if defined(__linux__)
    switch ((unsigned long)fs.f_type) {
    case BTRFS_SUPER_MAGIC:
        return 0;
    case EXT4_SUPER_MAGIC:
    case F2FS_SUPER_MAGIC:
    case TMPFS_MAGIC:
    case OVERLAYFS_SUPER_MAGIC: {
        int flags = 0;
        if (ioctl(dir, FS_IOC_GETFLAGS, &flags) == 0)
            return flags & FS_CASEFOLD_FL ? 2 : 0;
        // Older tmpfs kernels did not support the ioctl or casefolding.
        if (fs.f_type == TMPFS_MAGIC && errno == ENOTTY) return 0;
        return -1;
    }
    default:
        return fail(ENOTSUP);
    }
#elif defined(__APPLE__)
    if (strcmp(fs.f_fstypename, "apfs") != 0 && strcmp(fs.f_fstypename, "hfs") != 0)
        return fail(ENOTSUP);
    long sensitive = fpathconf(dir, _PC_CASE_SENSITIVE);
    if (sensitive < 0) return fail(ENOTSUP);
    // These filesystems also apply Unicode-specific filename rules.
    return sensitive ? 1 : 2;
#endif
}

int32_t keel_confined_fs_name_mode(int32_t root, const char *parent) {
    if (strcmp(parent, ".") == 0) return name_mode(root);
    int dir = resolve(root, parent, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0) return -1;
    int mode = name_mode(dir);
    int error = errno;
    close(dir);
    return mode < 0 ? fail(error) : mode;
}

int64_t keel_confined_fs_open_dir(int64_t address, int32_t root, const char *path) {
    struct backend *backend = (struct backend *)(intptr_t)address;
    if (!reserve_handle(backend)) return fail(EMFILE);
    int fd = resolve(root, path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) return -1;
    return install_handle(backend, fd, true, false, false);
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

int64_t keel_confined_fs_open_file(int64_t address, int32_t root, const char *path,
                                  bool read, bool write, bool create, bool exclusive, bool truncate) {
    struct backend *backend = (struct backend *)(intptr_t)address;
    if (!reserve_handle(backend)) return fail(EMFILE);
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
    return install_handle(backend, fd, false, read, write);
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

static int rename_no_replace(int source, const char *from, int target, const char *to) {
#if defined(__linux__)
    int status = (int)syscall(SYS_renameat2, source, from, target, to, RENAME_NOREPLACE);
#elif defined(__APPLE__)
    int status = renameatx_np(source, from, target, to,
                              RENAME_EXCL | RENAME_NOFOLLOW_ANY | RENAME_RESOLVE_BENEATH);
#endif
    return status < 0 && errno == EINVAL ? fail(ENOTSUP) : status;
}

int32_t keel_confined_fs_rename(int32_t root, const char *from, const char *to) {
    struct entry_info entry;
    if (path_info(root, from, &entry) < 0) return -1;
    if (entry.kind == ENTRY_SYMLINK) return fail(ELOOP);
    if (entry.kind != ENTRY_FILE && entry.kind != ENTRY_DIRECTORY) return fail(EISDIR);
    if (path_info(root, to, &entry) == 0) return fail(entry.kind == ENTRY_SYMLINK ? ELOOP : EEXIST);
    if (errno != ENOENT) return -1;
    if (nested(from) || nested(to)) return fail(ENOTSUP);
    return rename_no_replace(root, from, root, to);
}

static int write_and_sync(int file, const uint8_t *data, int64_t count) {
    if (keel_confined_fs_write_at(file, data, count, 0) < 0) return -1;
    int status;
    do { status = fsync(file); } while (status < 0 && errno == EINTR);
    return status;
}

#if defined(__linux__)
static int link_staged_file(int file, int root, const char *path) {
    int status = linkat(file, "", root, path, AT_EMPTY_PATH);
    if (status == 0 || errno != ENOENT) return status;

    // Without CAP_DAC_READ_SEARCH, use the kernel's procfs link to the fd.
    int proc = open("/proc/self/fd", O_PATH | O_DIRECTORY | O_CLOEXEC);
    if (proc < 0) return errno == ENOENT ? fail(ENOTSUP) : -1;
    struct statfs fs;
    if (fstatfs(proc, &fs) < 0) return close_failed(proc, errno);
    if (fs.f_type != PROC_SUPER_MAGIC) return close_failed(proc, ENOTSUP);
    char descriptor[32];
    snprintf(descriptor, sizeof(descriptor), "%d", file);
    status = linkat(proc, descriptor, root, path, AT_SYMLINK_FOLLOW);
    if (status < 0) return close_failed(proc, errno);
    close(proc);
    return 0;
}

static int publish_file(int root, const char *path, const uint8_t *data, int64_t count) {
    int file;
    do { file = openat(root, ".", O_TMPFILE | O_WRONLY | O_CLOEXEC, 0600); }
    while (file < 0 && errno == EINTR);
    if (file < 0) return errno == EINVAL || errno == EISDIR ? fail(ENOTSUP) : -1;

    if (write_and_sync(file, data, count) < 0) return close_failed(file, errno);
    // The first directory entry for this inode is the final name.
    if (link_staged_file(file, root, path) < 0) return close_failed(file, errno);
    close(file);
    return 0;
}
#elif defined(__APPLE__)
static int open_staging_dir(int root, int location) {
    char path[MAXPATHLEN];
    size_t size = confstr(location, path, sizeof(path));
    if (size < 2 || size > sizeof(path)) return fail(ENOTSUP);
    if (path[size - 2] == '/') path[size - 2] = '\0';
    int dir = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dir < 0) return -1;

    struct stat root_info, dir_info;
    struct statfs fs;
    if (fstat(root, &root_info) < 0 || fstat(dir, &dir_info) < 0 || fstatfs(dir, &fs) < 0)
        return close_failed(dir, errno);
    if (dir_info.st_dev != root_info.st_dev || dir_info.st_ino == root_info.st_ino ||
        dir_info.st_uid != geteuid() || (dir_info.st_mode & (S_IRWXG | S_IRWXO)) != 0 ||
        (fs.f_flags & MNT_IGNORE_OWNERSHIP) != 0)
        return close_failed(dir, ENOTSUP);

    // An extended ACL can grant access even when the mode is private.
    acl_t acl = acl_get_fd_np(dir, ACL_TYPE_EXTENDED);
    if (acl) {
        acl_free(acl);
        return close_failed(dir, ENOTSUP);
    }
    if (errno != ENOENT) return close_failed(dir, errno);
    return dir;
}

static int detach_staging_file(int dir, const char *name, int file) {
    // Reject a replacement already present at lookup.
    struct stat opened, entry;
    if (fstat(file, &opened) < 0 || fstatat(dir, name, &entry, AT_SYMLINK_NOFOLLOW) < 0)
        return -1;
    if (entry.st_dev != opened.st_dev || entry.st_ino != opened.st_ino || opened.st_nlink != 1)
        return fail(ESTALE);

    // XNU has no O_TMPFILE, funlink, or inode-conditioned unlinkat. This
    // name-based unlink trusts processes with the staging directory owner's
    // UID. A swap after the check can remove a replacement and leave the
    // original linked. Require zero links on our descriptor before writing.
    if (unlinkat(dir, name, AT_SYMLINK_NOFOLLOW_ANY | AT_RESOLVE_BENEATH) < 0) return -1;
    if (fstat(file, &opened) < 0) return -1;
    return opened.st_nlink == 0 ? 0 : fail(ESTALE);
}

static int create_staging_file(int dir) {
    for (int attempt = 0; attempt < 32; ++attempt) {
        uint64_t nonce;
        char name[sizeof(".keel-stage-") + 16];
        arc4random_buf(&nonce, sizeof(nonce));
        snprintf(name, sizeof(name), ".keel-stage-%016" PRIx64, nonce);
        int file;
        do { file = openat(dir, name, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0600); }
        while (file < 0 && errno == EINTR);
        if (file >= 0) {
            if (detach_staging_file(dir, name, file) < 0) return close_failed(file, errno);
            return file;
        }
        if (errno != EEXIST) return -1;
    }
    return fail(EBUSY);
}

static int publish_file(int root, const char *path, const uint8_t *data, int64_t count) {
    // Keep the source entry outside the destination writer's directory.
    int dir = open_staging_dir(root, _CS_DARWIN_USER_TEMP_DIR);
    if (dir < 0 && errno == ENOTSUP)
        dir = open_staging_dir(root, _CS_DARWIN_USER_CACHE_DIR);
    if (dir < 0) return -1;
    int file = create_staging_file(dir);
    if (file < 0) return close_failed(dir, errno);
    close(dir);

    if (write_and_sync(file, data, count) < 0) return close_failed(file, errno);
    // fclonefileat requires a readable source fd and a vacant destination.
    if (fclonefileat(file, root, path, CLONE_NOFOLLOW_ANY | CLONE_RESOLVE_BENEATH) < 0)
        return close_failed(file, errno);
    close(file);
    return 0;
}
#endif

int32_t keel_confined_fs_create_file_atomic(int32_t root, const char *path,
                                           const uint8_t *data, int64_t count) {
    if (nested(path)) return fail(ENOTSUP);
    return publish_file(root, path, data, count);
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
