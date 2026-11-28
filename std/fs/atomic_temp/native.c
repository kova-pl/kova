#define _GNU_SOURCE
#define _DARWIN_C_SOURCE

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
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
#include <sys/random.h>
#include <sys/syscall.h>
#elif defined(__APPLE__)
#include <sys/acl.h>
#include <sys/mount.h>
#include <sys/param.h>
#endif

#ifndef NAME_MAX
#define NAME_MAX 255
#endif

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

// Kept in sync with std.fs.atomic_temp. Errno values differ between POSIX
// hosts, so capability-policy failures use a private negative status.
#define KEEL_ATOMIC_ERR_PATH_ESCAPE 4096
#define KEEL_ATOMIC_ERR_INVALID_PATH 4097

enum cleanup_kind {
    CLEANUP_ATOMIC_FILE = 1,
    CLEANUP_TEMP_DIR,
};

struct cleanup_node {
    struct cleanup_node *next;
    enum cleanup_kind kind;
    void *owner;
};

struct staging_directory {
    int fd;
    char name[NAME_MAX + 1];
};

struct atomic_file {
    struct cleanup_node cleanup;
    struct staging_directory staging;
    int fd;
    int root_fd;
    int parent_fd;
    char *parent_path;
    int64_t offset;
    dev_t stage_dev;
    ino_t stage_ino;
    bool stage_present;
    int write_error;
    char destination[NAME_MAX + 1];
};

static const char stage_file_name[] = "file";

struct temp_dir {
    struct cleanup_node cleanup;
    int root_fd;
    int dir_fd;
    dev_t dev;
    ino_t ino;
    bool kept;
    char name[NAME_MAX + 1];
};

static pthread_mutex_t cleanup_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cleanup_idle = PTHREAD_COND_INITIALIZER;
static struct cleanup_node *cleanup_head;
static bool cleanup_exiting;
static unsigned active_operations;
static bool cleanup_atexit_registered;
static int64_t live_handles;

static void cleanup_all_at_exit(void);

#if defined(KEEL_ATOMIC_TEMP_TEST_HOOKS)
static int force_mkdir_collision;
static int force_stage_error;
static int force_file_sync_error;
static int force_partial_write_error;
static int (*created_directory_stat_error)(void);
static void (*before_temp_publish)(int, const char *);

void keel_atomic_temp_test_created_directory_stat_error(int (*hook)(void)) {
    __atomic_store_n(&created_directory_stat_error, hook, __ATOMIC_RELEASE);
}

void keel_atomic_temp_test_before_temp_publish(void (*hook)(int, const char *)) {
    __atomic_store_n(&before_temp_publish, hook, __ATOMIC_RELEASE);
}

void keel_atomic_temp_test_fail_partial_write(int32_t error) {
    __atomic_store_n(&force_partial_write_error, error, __ATOMIC_RELEASE);
}

void keel_atomic_temp_test_fail_next_mkdir(void) {
    __atomic_store_n(&force_mkdir_collision, 1, __ATOMIC_RELEASE);
}

void keel_atomic_temp_test_fail_next_stage(int32_t error) {
    __atomic_store_n(&force_stage_error, error, __ATOMIC_RELEASE);
}

void keel_atomic_temp_test_fail_next_file_sync(int32_t error) {
    __atomic_store_n(&force_file_sync_error, error, __ATOMIC_RELEASE);
}
#endif

static int64_t fail(int error) {
    if (error == 0) error = EIO;
    errno = error;
    return -(int64_t)error;
}

static int fail_status(int error) {
    if (error == 0) error = EIO;
    errno = error;
    return -error;
}

static int dup_cloexec(int fd) {
    int copy;
    do {
        copy = fcntl(fd, F_DUPFD_CLOEXEC, 0);
    } while (copy < 0 && errno == EINTR);
    return copy;
}

static bool random_bytes(uint8_t *out, size_t count) {
#if defined(__APPLE__)
    arc4random_buf(out, count);
    return true;
#elif defined(__linux__)
    return getentropy(out, count) == 0;
#else
    (void)out;
    (void)count;
    errno = ENOTSUP;
    return false;
#endif
}

static bool random_hex(char *out, size_t digits) {
    static const char alphabet[] = "0123456789abcdef";
    uint8_t bytes[16];
    if (digits > sizeof(bytes) * 2 ||
        !random_bytes(bytes, (digits + 1) / 2))
        return false;
    for (size_t index = 0; index < digits; ++index) {
        uint8_t byte = bytes[index / 2];
        out[index] = alphabet[index % 2 == 0 ? (byte >> 4) : (byte & 15)];
    }
    return true;
}

// Normal exit may run on a different thread from a live resource's owner.
// Admit operations before touching handles and drain them before exit cleanup.
static int begin_operation(void) {
    pthread_mutex_lock(&cleanup_lock);
    int error = 0;
    if (cleanup_exiting) {
        error = EBADF;
    } else if (!cleanup_atexit_registered) {
        if (atexit(cleanup_all_at_exit) != 0)
            error = ENOMEM;
        else
            cleanup_atexit_registered = true;
    }
    if (error == 0) ++active_operations;
    pthread_mutex_unlock(&cleanup_lock);
    return error;
}

static int64_t end_operation(int64_t result) {
    pthread_mutex_lock(&cleanup_lock);
    if (--active_operations == 0 && cleanup_exiting)
        pthread_cond_signal(&cleanup_idle);
    pthread_mutex_unlock(&cleanup_lock);
    return result;
}

static void cleanup_register(struct cleanup_node *node, enum cleanup_kind kind,
                             void *owner) {
    pthread_mutex_lock(&cleanup_lock);
    node->kind = kind;
    node->owner = owner;
    node->next = cleanup_head;
    cleanup_head = node;
    ++live_handles;
    pthread_mutex_unlock(&cleanup_lock);
}

static void cleanup_retire(struct cleanup_node *node) {
    pthread_mutex_lock(&cleanup_lock);
    struct cleanup_node **cursor = &cleanup_head;
    while (*cursor != node) cursor = &(*cursor)->next;
    *cursor = node->next;
    --live_handles;
    pthread_mutex_unlock(&cleanup_lock);
}

static bool close_fd(int *fd) {
    if (*fd < 0) return true;
    int value = *fd;
    *fd = -1;
    if (close(value) == 0) return true;
    return false;
}

static int sync_descriptor(int fd) {
    int status;
    do {
        status = fsync(fd);
    } while (status < 0 && errno == EINTR);
    return status;
}

#if defined(__APPLE__)
static int verify_beneath(int root, int fd, bool allow_root) {
    struct statfs root_fs;
    struct statfs child_fs;
    if (fstatfs(root, &root_fs) < 0 || fstatfs(fd, &child_fs) < 0) return -1;
    if (memcmp(&root_fs.f_fsid, &child_fs.f_fsid, sizeof(root_fs.f_fsid)) != 0)
        return fail_status(EXDEV);

    char root_path[MAXPATHLEN];
    char actual[MAXPATHLEN];
    if (fcntl(root, F_GETPATH, root_path) < 0) return -1;
    if (fcntl(fd, F_GETPATH, actual) < 0) return -1;
    size_t length = strlen(root_path);
    if (length == 0) return fail_status(EIO);
    if (strcmp(root_path, actual) == 0) return allow_root ? 0 : fail_status(ENOTCAPABLE);
    if (strncmp(root_path, actual, length) != 0 ||
        (root_path[length - 1] != '/' && actual[length] != '/'))
        return fail_status(ENOTCAPABLE);
    return 0;
}
#endif

// Name-based mutation is safe only while other principals cannot replace
// entries. A Darwin ACL can grant rights beyond the POSIX mode, including
// inherited rights on newly created entries.
static int verify_private_directory(int fd) {
    struct stat info;
    if (fstat(fd, &info) < 0) return -1;
    if (info.st_uid != geteuid() || (info.st_mode & (S_IWGRP | S_IWOTH)))
        return fail_status(EACCES);
#if defined(__APPLE__)
    struct statfs filesystem;
    if (fstatfs(fd, &filesystem) < 0) return -1;
    if (filesystem.f_flags & MNT_IGNORE_OWNERSHIP) return fail_status(EACCES);
    acl_t acl = acl_get_fd_np(fd, ACL_TYPE_EXTENDED);
    if (acl) {
        acl_entry_t entry;
        int status = acl_get_entry(acl, ACL_FIRST_ENTRY, &entry);
        int error = errno;
        acl_free(acl);
        if (status < 0 && error != EINVAL) return fail_status(error);
        if (status == 0) return fail_status(EACCES);
    } else if (errno != ENOENT && errno != ENOTSUP) {
        return -1;
    }
#endif
    return 0;
}

#if defined(__linux__)
static int resolve_linux_entry(int root, const char *path, int flags) {
    const struct open_how how = {
        .flags = (uint64_t)(flags | O_CLOEXEC),
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV,
    };
    int fd;
    do {
        fd = (int)syscall(SYS_openat2, root, path, &how, sizeof(how));
    } while (fd < 0 && errno == EINTR);
    if (fd < 0 && (errno == ENOSYS || errno == EINVAL)) return fail_status(ENOTSUP);
    return fd;
}
#endif

static int resolve_directory(int root, const char *path, int access) {
#if defined(__linux__)
    return resolve_linux_entry(root, path, access | O_DIRECTORY);
#elif defined(__APPLE__)
    int fd;
    do {
        fd = openat(root, path,
                    access | O_DIRECTORY | O_CLOEXEC | O_RESOLVE_BENEATH |
                        O_NOFOLLOW_ANY,
                    0);
    } while (fd < 0 && errno == EINTR);

    if (fd >= 0 && verify_beneath(root, fd, false) < 0) {
        int error = errno;
        close(fd);
        return fail_status(error);
    }
    return fd;
#else
    (void)root;
    (void)path;
    (void)access;
    return fail_status(ENOTSUP);
#endif
}

static bool same_inode(const struct stat *a, const struct stat *b) {
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}

static int unlink_same_directory(int parent, const char *name, dev_t dev, ino_t ino) {
    struct stat current;
    if (fstatat(parent, name, &current, AT_SYMLINK_NOFOLLOW) < 0)
        return errno == ENOENT ? 0 : errno;
    if (!S_ISDIR(current.st_mode) || current.st_dev != dev || current.st_ino != ino) return 0;
    if (unlinkat(parent, name, AT_REMOVEDIR) < 0 && errno != ENOENT) return errno;
    return 0;
}

#if defined(__linux__)
static int chmod_path_descriptor(int fd, mode_t mode) {
#if defined(SYS_fchmodat2)
    if (syscall(SYS_fchmodat2, fd, "", mode, AT_EMPTY_PATH) == 0) return 0;
    if (errno != ENOSYS && errno != EINVAL) return -1;
#endif
    // Older Linux kernels can address an O_PATH fd via procfs.
    char path[64];
    snprintf(path, sizeof(path), "/proc/self/fd/%d", fd);
    return chmod(path, mode);
}
#endif

static int open_private_directory(int parent, const char *name, const struct stat *expected) {
    if (expected->st_mode & (S_IRWXG | S_IRWXO))
        return fail_status(EACCES);

    int fd = resolve_directory(parent, name, O_RDONLY);
    if (fd < 0 && errno != EACCES) return -1;
#if defined(__linux__)
    const bool path_only = fd < 0;
    if (path_only) fd = resolve_directory(parent, name, O_PATH);
#elif defined(__APPLE__)
    // Darwin has no path-only fd for a directory masked to mode 000.
    if (fd < 0 && fchmodat(parent, name, 0700, AT_SYMLINK_NOFOLLOW) == 0)
        fd = resolve_directory(parent, name, O_RDONLY);
#endif
    if (fd < 0) return -1;

    struct stat actual;
    int error = 0;
    if (fstat(fd, &actual) < 0)
        error = errno;
    else if (!same_inode(expected, &actual))
        error = ESTALE;
    else if (verify_private_directory(fd) < 0)
        error = errno;
    if (error == 0) {
#if defined(__linux__)
        if (path_only) {
            int readable = chmod_path_descriptor(fd, 0700) == 0
                ? resolve_directory(fd, ".", O_RDONLY)
                : -1;
            error = errno;
            close(fd);
            return readable >= 0 ? readable : fail_status(error);
        }
#endif
        if (fchmod(fd, 0700) == 0) return fd;
        error = errno;
    }
    close(fd);
    return fail_status(error);
}

static int stat_created_directory(int parent, const char *name, struct stat *identity) {
#if defined(KEEL_ATOMIC_TEMP_TEST_HOOKS)
    int (*hook)(void) = __atomic_load_n(&created_directory_stat_error, __ATOMIC_ACQUIRE);
    if (hook) {
        int error = hook();
        if (error != 0) return fail_status(error);
    }
#endif
    int status;
    do {
        status = fstatat(parent, name, identity, AT_SYMLINK_NOFOLLOW);
    } while (status < 0 && errno == EINTR);
    return status;
}

static int open_created_directory(int parent, const char *name, struct stat *identity) {
    // Capture the new entry from its protected parent before needing another fd.
    if (stat_created_directory(parent, name, identity) < 0) {
        int error = errno;
        // With no inode to compare, remove only an empty directory from a
        // parent that still excludes other writers.
        if (verify_private_directory(parent) == 0)
            (void)unlinkat(parent, name, AT_REMOVEDIR);
        return fail_status(error);
    }
    if (!S_ISDIR(identity->st_mode)) return fail_status(ENOTDIR);
    if (identity->st_uid != geteuid()) return fail_status(EACCES);

    int fd = open_private_directory(parent, name, identity);
    if (fd >= 0) return fd;

    int error = errno;
    if (verify_private_directory(parent) == 0)
        (void)unlink_same_directory(parent, name, identity->st_dev, identity->st_ino);
    return fail_status(error);
}

static int make_staging_directory(int parent, const char *destination,
                                  struct staging_directory *staging) {
    for (int attempt = 0; attempt < 64; ++attempt) {
        char suffix[33];
        if (!random_hex(suffix, sizeof(suffix) - 1)) return errno;
        suffix[sizeof(suffix) - 1] = '\0';
        snprintf(staging->name, sizeof(staging->name), ".keel-atomic-%s", suffix);
        if (destination && strcmp(staging->name, destination) == 0) continue;
        if (mkdirat(parent, staging->name, 0700) == 0) {
            struct stat identity;
            staging->fd = open_created_directory(parent, staging->name, &identity);
            return staging->fd >= 0 ? 0 : errno;
        }
        if (errno != EEXIST) return errno;
    }
    return EEXIST;
}

struct split_path {
    char *parent;
    char name[NAME_MAX + 1];
};

static int split_destination(const char *path, int64_t length, struct split_path *out) {
    if (!path || length <= 0 || length >= PATH_MAX) return fail_status(ENAMETOOLONG);
    if (memchr(path, '\0', (size_t)length)) return fail_status(KEEL_ATOMIC_ERR_INVALID_PATH);
    if (path[0] == '/' || path[length - 1] == '/')
        return fail_status(KEEL_ATOMIC_ERR_PATH_ESCAPE);

    char *normalized = malloc((size_t)length + 1);
    if (!normalized) return fail_status(ENOMEM);
    size_t input = 0;
    size_t output = 0;
    while (input < (size_t)length) {
        while (input < (size_t)length && path[input] == '/') ++input;
        if (input == (size_t)length) break;
        size_t start = input;
        while (input < (size_t)length && path[input] != '/') ++input;
        size_t component = input - start;
        if (component == 1 && path[start] == '.') {
            if (input < (size_t)length) continue;
            free(normalized);
            return fail_status(KEEL_ATOMIC_ERR_INVALID_PATH);
        }
        if (component == 2 && path[start] == '.' && path[start + 1] == '.') {
            free(normalized);
            return fail_status(KEEL_ATOMIC_ERR_PATH_ESCAPE);
        }
        if (component > NAME_MAX) {
            free(normalized);
            return fail_status(ENAMETOOLONG);
        }
        if (output != 0) normalized[output++] = '/';
        memcpy(normalized + output, path + start, component);
        output += component;
    }
    if (output == 0) {
        free(normalized);
        return fail_status(KEEL_ATOMIC_ERR_INVALID_PATH);
    }
    normalized[output] = '\0';

    char *slash = strrchr(normalized, '/');
    if (slash) {
        *slash = '\0';
        memcpy(out->name, slash + 1, strlen(slash + 1) + 1);
        out->parent = normalized;
    } else {
        memcpy(out->name, normalized, output + 1);
        free(normalized);
    }
    return 0;
}

static int resolve_private_parent(int root, char *path) {
    if (verify_private_directory(root) < 0) return -1;
    if (!path) return dup_cloexec(root);

    // Check each directory before using it to resolve the next component.
    int parent = root;
    for (char *component = path;;) {
        char *slash = strchr(component, '/');
        int access = O_RDONLY;
        if (slash) {
            *slash = '\0';
#if defined(__linux__)
            access = O_PATH;
#elif defined(__APPLE__)
            access = O_SEARCH;
#endif
        }
        int child = resolve_directory(parent, component, access);
        int error = errno;
        if (parent != root) close(parent);
        if (slash) *slash = '/';
        if (child < 0) return fail_status(error);
        if (verify_private_directory(child) < 0) {
            error = errno;
            close(child);
            return fail_status(error);
        }
        if (!slash) return child;
        parent = child;
        component = slash + 1;
    }
}

static int atomic_file_cleanup_stage(struct atomic_file *file) {
    if (!file->stage_present) return 0;
    file->stage_present = false;
    if (verify_private_directory(file->parent_fd) < 0) return errno;
    if (verify_private_directory(file->staging.fd) < 0) return errno;

    struct stat current;
    if (fstatat(file->staging.fd, stage_file_name, &current, AT_SYMLINK_NOFOLLOW) < 0)
        return errno == ENOENT ? 0 : errno;
    if (!S_ISREG(current.st_mode) || current.st_dev != file->stage_dev ||
        current.st_ino != file->stage_ino)
        return 0;
    if (unlinkat(file->staging.fd, stage_file_name, 0) < 0 && errno != ENOENT)
        return errno;
    return 0;
}

static int staging_directory_release(int parent, struct staging_directory *staging) {
    if (staging->fd < 0) return 0;
    struct stat info;
    int error;
    if (verify_private_directory(parent) < 0 || fstat(staging->fd, &info) < 0)
        error = errno;
    else
        error = unlink_same_directory(parent, staging->name, info.st_dev, info.st_ino);
    if (!close_fd(&staging->fd) && error == 0) error = errno;
    return error;
}

static int unlink_non_directory(int parent, const char *name) {
#if defined(__linux__)
    // Same-device bind mounts have the same st_dev as ordinary children.
    // O_PATH | O_NOFOLLOW lets the confined lookup inspect a symlink itself.
    int entry = resolve_linux_entry(parent, name, O_PATH | O_NOFOLLOW);
    if (entry >= 0) {
        close(entry);
    } else if (errno != EMFILE && errno != ENFILE) {
        return errno == ENOENT ? 0 : errno;
    }
#endif
    if (unlinkat(parent, name, 0) == 0 || errno == ENOENT) return 0;
#if defined(__linux__)
    // When the scan holds the last fd, unlinkat still refuses mount points.
    if (entry < 0 && errno == EBUSY) return EXDEV;
#endif
    return errno;
}

static int remove_directory_contents(int fd, int depth, dev_t root_dev) {
    if (depth > 256) return ELOOP;
    if (verify_private_directory(fd) < 0) return errno;
    // Start a fresh directory scan on the pinned inode. A duplicated
    // descriptor can retain a stale directory view on overlay filesystems.
    int scan;
    do {
        scan = openat(fd, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    } while (scan < 0 && errno == EINTR);
    if (scan < 0) return errno;
    DIR *stream = fdopendir(scan);
    if (!stream) {
        int error = errno;
        close(scan);
        return error;
    }

    int first_error = 0;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(stream);
        if (!entry) {
            if (errno != 0 && first_error == 0) first_error = errno;
            break;
        }
        if (strcmp(entry->d_name, ".") == 0 || strcmp(entry->d_name, "..") == 0) continue;

        struct stat info;
        if (fstatat(fd, entry->d_name, &info, AT_SYMLINK_NOFOLLOW) < 0) {
            if (errno != ENOENT && first_error == 0) first_error = errno;
            continue;
        }
        if (info.st_dev != root_dev) {
            // Never cross into a mounted filesystem from a temporary tree.
            if (first_error == 0) first_error = EXDEV;
            continue;
        }

        int status;
        if (S_ISDIR(info.st_mode)) {
            int child = resolve_directory(fd, entry->d_name, O_RDONLY);
            if (child < 0) {
                if (errno != ENOENT && first_error == 0) first_error = errno;
                continue;
            }
            struct stat child_info;
            if (fstat(child, &child_info) < 0)
                status = errno;
            else if (child_info.st_dev != info.st_dev || child_info.st_ino != info.st_ino)
                status = ESTALE;
            else
                status = remove_directory_contents(child, depth + 1, root_dev);
            if (status == 0)
                status = unlink_same_directory(fd, entry->d_name, info.st_dev, info.st_ino);
            close(child);
        } else {
            status = unlink_non_directory(fd, entry->d_name);
        }
        if (status != 0 && first_error == 0) first_error = status;
    }
    if (closedir(stream) < 0 && first_error == 0) first_error = errno;
    return first_error;
}

static int temp_dir_cleanup(struct temp_dir *directory) {
    if (verify_private_directory(directory->root_fd) < 0) return errno;
    struct stat current;
    if (fstatat(directory->root_fd, directory->name, &current, AT_SYMLINK_NOFOLLOW) < 0)
        return errno == ENOENT ? 0 : errno;
    if (!S_ISDIR(current.st_mode) || current.st_dev != directory->dev ||
        current.st_ino != directory->ino)
        return 0;

    int error = remove_directory_contents(directory->dir_fd, 0, directory->dev);
    if (error != 0) return error;
    return unlink_same_directory(directory->root_fd, directory->name,
                                 directory->dev, directory->ino);
}

static int atomic_file_release(struct atomic_file *file) {
    int error = atomic_file_cleanup_stage(file);
    if (!close_fd(&file->fd) && error == 0) error = errno;
    int staging_error = staging_directory_release(file->parent_fd, &file->staging);
    if (error == 0) error = staging_error;
    close_fd(&file->parent_fd);
    close_fd(&file->root_fd);
    free(file->parent_path);
    cleanup_retire(&file->cleanup);
    free(file);
    return error;
}

static int temp_dir_release(struct temp_dir *directory) {
    int error = directory->kept ? 0 : temp_dir_cleanup(directory);
    close_fd(&directory->dir_fd);
    close_fd(&directory->root_fd);
    cleanup_retire(&directory->cleanup);
    free(directory);
    return error;
}

static void cleanup_all_at_exit(void) {
    pthread_mutex_lock(&cleanup_lock);
    cleanup_exiting = true;
    while (active_operations != 0)
        pthread_cond_wait(&cleanup_idle, &cleanup_lock);
    pthread_mutex_unlock(&cleanup_lock);

    // No operation can enter once shutdown begins. Release also removes the
    // node from the registry.
    while (cleanup_head) {
        struct cleanup_node *node = cleanup_head;
        if (node->kind == CLEANUP_ATOMIC_FILE)
            (void)atomic_file_release(node->owner);
        else
            (void)temp_dir_release(node->owner);
    }
}

int64_t keel_atomic_temp_root_open(const char *path, int64_t length) {
    if (!path || length <= 0 || length >= PATH_MAX) return fail(ENAMETOOLONG);
    if (memchr(path, '\0', (size_t)length))
        return fail(KEEL_ATOMIC_ERR_INVALID_PATH);
    char *copy = malloc((size_t)length + 1);
    if (!copy) return fail(ENOMEM);
    memcpy(copy, path, (size_t)length);
    copy[length] = '\0';

    char *resolved = realpath(copy, NULL);
    free(copy);
    if (!resolved) return fail(errno);
    int fd = open(resolved, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    int error = errno;
    free(resolved);
    if (fd < 0) return fail(error);
    if (fd == 0) {
        int nonzero = fcntl(fd, F_DUPFD_CLOEXEC, 1);
        error = errno;
        close(fd);
        if (nonzero < 0) return fail(error);
        fd = nonzero;
    }
    return fd;
}

void keel_atomic_temp_root_close(int64_t fd) {
    if (fd >= 0) close((int)fd);
}

static int64_t atomic_file_create(int64_t root_fd, const char *destination,
                                  int64_t length) {
    if (root_fd < 0) return fail(EBADF);
    struct split_path path = {0};
    int status = split_destination(destination, length, &path);
    if (status != 0) return status;

    int parent = resolve_private_parent((int)root_fd, path.parent);
    if (parent < 0) {
        int error = errno;
        free(path.parent);
        return fail(error);
    }

    struct atomic_file *file = calloc(1, sizeof(*file));
    if (!file) {
        close(parent);
        free(path.parent);
        return fail(ENOMEM);
    }
    file->fd = -1;
    file->staging.fd = -1;
    file->root_fd = -1;
    file->parent_fd = parent;
    file->parent_path = path.parent;
    memcpy(file->destination, path.name, strlen(path.name) + 1);

    int error = 0;
    if (path.parent) {
        file->root_fd = dup_cloexec((int)root_fd);
        if (file->root_fd < 0) error = errno;
    }
#if defined(KEEL_ATOMIC_TEMP_TEST_HOOKS)
    if (error == 0)
        error = __atomic_exchange_n(&force_stage_error, 0, __ATOMIC_ACQ_REL);
#endif
    if (error == 0)
        error = make_staging_directory(parent, file->destination, &file->staging);
    if (error == 0) {
        file->fd = openat(file->staging.fd, stage_file_name,
                          O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
        if (file->fd < 0) error = errno;
    }

    if (file->fd >= 0) {
        struct stat info;
        if (fstat(file->fd, &info) == 0) {
            file->stage_dev = info.st_dev;
            file->stage_ino = info.st_ino;
            file->stage_present = true;
            if (fchmod(file->fd, 0600) == 0) {
                cleanup_register(&file->cleanup, CLEANUP_ATOMIC_FILE, file);
                return (int64_t)(intptr_t)file;
            }
        }
        error = errno;
        (void)atomic_file_cleanup_stage(file);
        close_fd(&file->fd);
    }
    (void)staging_directory_release(parent, &file->staging);
    close(parent);
    close_fd(&file->root_fd);
    free(file->parent_path);
    free(file);
    return fail(error);
}

int64_t keel_atomic_temp_file_create(int64_t root_fd, const char *destination,
                                    int64_t length) {
    int error = begin_operation();
    if (error != 0) return fail(error);
    return end_operation(atomic_file_create(root_fd, destination, length));
}

static int64_t atomic_file_write(struct atomic_file *file, const uint8_t *data,
                                 int64_t count) {
    if (!file) return fail(EBADF);
    if (file->write_error != 0) return fail(file->write_error);
    if (count < 0 || (!data && count != 0)) return fail(EINVAL);
    if (count > INT64_MAX - file->offset) return fail(EFBIG);

#if defined(KEEL_ATOMIC_TEMP_TEST_HOOKS)
    int forced_error = 0;
    if (count > 3)
        forced_error = __atomic_exchange_n(&force_partial_write_error, 0, __ATOMIC_ACQ_REL);
#endif
    int64_t written = 0;
    while (written < count) {
        size_t chunk = (size_t)((count - written) > (1 << 30) ? (1 << 30)
                                                               : (count - written));
        ssize_t result;
#if defined(KEEL_ATOMIC_TEMP_TEST_HOOKS)
        if (forced_error != 0 && written == 0) chunk = 3;
        if (forced_error != 0 && written != 0) {
            errno = forced_error;
            result = -1;
        } else
#endif
        {
            result = pwrite(file->fd, data + written, chunk, (off_t)(file->offset + written));
        }
        if (result > 0) {
            written += result;
            continue;
        }
        if (result < 0 && errno == EINTR) continue;
        int error = result == 0 ? EIO : errno;
        if (written != 0) file->write_error = error;
        return fail(error);
    }
    file->offset += written;
    return written;
}

int64_t keel_atomic_temp_file_write(int64_t handle, const uint8_t *data,
                                    int64_t count) {
    int error = begin_operation();
    if (error != 0) return fail(error);
    return end_operation(atomic_file_write((struct atomic_file *)(intptr_t)handle,
                                           data, count));
}

static int sync_file(struct atomic_file *file) {
    if (!file) return fail_status(EBADF);
    if (file->write_error != 0) return fail_status(file->write_error);
#if defined(KEEL_ATOMIC_TEMP_TEST_HOOKS)
    int forced_error =
        __atomic_exchange_n(&force_file_sync_error, 0, __ATOMIC_ACQ_REL);
    if (forced_error != 0) return fail_status(forced_error);
#endif
    return sync_descriptor(file->fd) == 0 ? 0 : fail_status(errno);
}

int32_t keel_atomic_temp_file_sync(int64_t handle) {
    int error = begin_operation();
    if (error != 0) return fail_status(error);
    return (int32_t)end_operation(sync_file((struct atomic_file *)(intptr_t)handle));
}

int32_t keel_atomic_temp_file_flush(int64_t handle) {
    return keel_atomic_temp_file_sync(handle);
}

static int verify_destination_parent(struct atomic_file *file) {
    if (!file->parent_path) return verify_private_directory(file->parent_fd);

    int resolved = resolve_private_parent(file->root_fd, file->parent_path);
    if (resolved < 0) return -1;
    struct stat held;
    struct stat current;
    int error = 0;
    if (fstat(file->parent_fd, &held) < 0 || fstat(resolved, &current) < 0)
        error = errno;
    else if (!same_inode(&held, &current))
        error = ESTALE;
    close(resolved);
    return error == 0 ? 0 : fail_status(error);
}

static int publish_file(struct atomic_file *file) {
    int status = sync_file(file);
    if (status != 0) return status;
    if (verify_destination_parent(file) < 0) return fail_status(errno);
    if (verify_private_directory(file->staging.fd) < 0) return fail_status(errno);

    // Resolve the source relative to the held staging directory. Replacing
    // the workspace's name in the destination parent cannot redirect it.
    struct stat current;
    if (fstatat(file->staging.fd, stage_file_name, &current, AT_SYMLINK_NOFOLLOW) < 0)
        return fail_status(errno);
    if (!S_ISREG(current.st_mode) || current.st_dev != file->stage_dev ||
        current.st_ino != file->stage_ino)
        return fail_status(ESTALE);
    if (renameat(file->staging.fd, stage_file_name, file->parent_fd, file->destination) < 0)
        return fail_status(errno);
    file->stage_present = false;

    // The rename is visible. Sync both sides and retire the empty workspace
    // before syncing its parent. These operations cannot roll back the rename.
    (void)sync_descriptor(file->staging.fd);
    (void)staging_directory_release(file->parent_fd, &file->staging);
    (void)sync_descriptor(file->parent_fd);
    return 0;
}

int32_t keel_atomic_temp_file_commit(int64_t handle) {
    int error = begin_operation();
    if (error != 0) return fail_status(error);
    struct atomic_file *file = (struct atomic_file *)(intptr_t)handle;
    int status = publish_file(file);
    if (file) (void)atomic_file_release(file);
    if (status != 0) errno = -status;
    return (int32_t)end_operation(status);
}

int32_t keel_atomic_temp_file_abort(int64_t handle) {
    if (handle == 0) return 0;
    int error = begin_operation();
    if (error == EBADF) return 0;
    if (error != 0) return fail_status(error);
    error = atomic_file_release((struct atomic_file *)(intptr_t)handle);
    return (int32_t)end_operation(error == 0 ? 0 : fail_status(error));
}

void keel_atomic_temp_file_destroy(int64_t handle) {
    (void)keel_atomic_temp_file_abort(handle);
}

static const char stage_dir_name[] = "directory";

static int publish_temp_directory(struct temp_dir *directory, int staging_fd,
                                  const char *prefix) {
    for (int attempt = 0; attempt < 64; ++attempt) {
        char suffix[33];
        if (!random_hex(suffix, sizeof(suffix) - 1)) return errno ? errno : EIO;
        suffix[sizeof(suffix) - 1] = '\0';
        int named = snprintf(directory->name, sizeof(directory->name),
                             ".%s-%s-%d", prefix, suffix, attempt);
        if (named < 0 || (size_t)named >= sizeof(directory->name)) return ENAMETOOLONG;
#if defined(KEEL_ATOMIC_TEMP_TEST_HOOKS)
        if (__atomic_exchange_n(&force_mkdir_collision, 0, __ATOMIC_ACQ_REL) != 0)
            continue;
        void (*hook)(int, const char *) =
            __atomic_exchange_n(&before_temp_publish, NULL, __ATOMIC_ACQ_REL);
        if (hook) hook(directory->root_fd, directory->name);
#endif
        if (verify_private_directory(directory->root_fd) < 0 ||
            verify_private_directory(staging_fd) < 0)
            return errno;
        struct stat current;
        if (fstatat(staging_fd, stage_dir_name, &current, AT_SYMLINK_NOFOLLOW) < 0)
            return errno;
        if (!S_ISDIR(current.st_mode) || current.st_dev != directory->dev ||
            current.st_ino != directory->ino)
            return ESTALE;

        // Publish the pinned directory only if the public name is vacant.
        int status;
#if defined(__linux__)
        status = (int)syscall(SYS_renameat2, staging_fd, stage_dir_name,
                              directory->root_fd, directory->name, RENAME_NOREPLACE);
#elif defined(__APPLE__)
        status = renameatx_np(staging_fd, stage_dir_name, directory->root_fd,
                              directory->name, RENAME_EXCL | RENAME_NOFOLLOW_ANY |
                                  RENAME_RESOLVE_BENEATH);
#else
        return ENOTSUP;
#endif
        if (status == 0) return 0;
        if (errno == ENOSYS || errno == EINVAL) return ENOTSUP;
        if (errno != EEXIST) return errno;
    }
    return EEXIST;
}

static int make_temp_directory(struct temp_dir *directory, const char *prefix) {
    struct staging_directory staging = {.fd = -1};
    int error = make_staging_directory(directory->root_fd, NULL, &staging);
    if (error != 0) return error;

    struct stat info;
    if (mkdirat(staging.fd, stage_dir_name, 0700) < 0) {
        error = errno;
    } else {
        directory->dir_fd = open_created_directory(staging.fd, stage_dir_name, &info);
        if (directory->dir_fd < 0) {
            error = errno;
        } else {
            directory->dev = info.st_dev;
            directory->ino = info.st_ino;
            error = publish_temp_directory(directory, staging.fd, prefix);
            if (error != 0 && verify_private_directory(staging.fd) == 0)
                (void)unlink_same_directory(staging.fd, stage_dir_name, info.st_dev, info.st_ino);
        }
    }
    (void)staging_directory_release(directory->root_fd, &staging);
    return error;
}

static int64_t temp_dir_create(int64_t root_fd, const char *prefix, int64_t length) {
    if (root_fd < 0) return fail(EBADF);
    if (!prefix || length <= 0 || length > 64 ||
        memchr(prefix, '\0', (size_t)length))
        return fail(KEEL_ATOMIC_ERR_INVALID_PATH);
    if (memchr(prefix, '/', (size_t)length))
        return fail(KEEL_ATOMIC_ERR_PATH_ESCAPE);
    if ((length == 1 && prefix[0] == '.') ||
        (length == 2 && prefix[0] == '.' && prefix[1] == '.'))
        return fail(KEEL_ATOMIC_ERR_INVALID_PATH);

    char prefix_copy[65];
    memcpy(prefix_copy, prefix, (size_t)length);
    prefix_copy[length] = '\0';
    struct temp_dir *directory = calloc(1, sizeof(*directory));
    if (!directory) return fail(ENOMEM);
    directory->root_fd = dup_cloexec((int)root_fd);
    directory->dir_fd = -1;

    int error = 0;
    if (directory->root_fd < 0 || verify_private_directory(directory->root_fd) < 0)
        error = errno;
    else
        error = make_temp_directory(directory, prefix_copy);
    if (error == 0) {
        cleanup_register(&directory->cleanup, CLEANUP_TEMP_DIR, directory);
        return (int64_t)(intptr_t)directory;
    }
    close_fd(&directory->dir_fd);
    close_fd(&directory->root_fd);
    free(directory);
    return fail(error);
}

int64_t keel_atomic_temp_dir_create(int64_t root_fd, const char *prefix,
                                    int64_t length) {
    int error = begin_operation();
    if (error != 0) return fail(error);
    return end_operation(temp_dir_create(root_fd, prefix, length));
}

static int64_t temp_dir_read_name(struct temp_dir *directory, uint8_t *out,
                                  int64_t capacity) {
    if (!directory) return fail(EBADF);
    size_t length = strlen(directory->name);
    if (capacity < 0 || length > (size_t)capacity) return fail(ENAMETOOLONG);
    if (!out) return fail(EINVAL);
    memcpy(out, directory->name, length);
    return (int64_t)length;
}

int64_t keel_atomic_temp_dir_read_name(int64_t handle, uint8_t *out,
                                       int64_t capacity) {
    int error = begin_operation();
    if (error != 0) return fail(error);
    return end_operation(temp_dir_read_name((struct temp_dir *)(intptr_t)handle,
                                            out, capacity));
}

int32_t keel_atomic_temp_dir_keep(int64_t handle) {
    if (handle == 0) return fail_status(EBADF);
    int error = begin_operation();
    if (error != 0) return fail_status(error);
    struct temp_dir *directory = (struct temp_dir *)(intptr_t)handle;
    directory->kept = true;
    close_fd(&directory->dir_fd);
    close_fd(&directory->root_fd);
    return (int32_t)end_operation(0);
}

int32_t keel_atomic_temp_dir_close(int64_t handle) {
    if (handle == 0) return 0;
    int error = begin_operation();
    if (error == EBADF) return 0;
    if (error != 0) return fail_status(error);
    error = temp_dir_release((struct temp_dir *)(intptr_t)handle);
    return (int32_t)end_operation(error == 0 ? 0 : fail_status(error));
}

int64_t keel_atomic_temp_live_handles(void) {
    pthread_mutex_lock(&cleanup_lock);
    int64_t count = live_handles;
    pthread_mutex_unlock(&cleanup_lock);
    return count;
}
