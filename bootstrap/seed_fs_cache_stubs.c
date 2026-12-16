/* Compatibility for the checked-in portable compiler seed. The seed imports
 * the legacy FS and cache ABI before it can compile the native Kova runtime.
 * These entry points belong exclusively to the private bootstrap link. */
#include "kova_pal_fs.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_host_os.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_mem.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <io.h>
#include <windows.h>
#else
#include <unistd.h>
#endif
#if defined(__APPLE__)
#include <CommonCrypto/CommonDigest.h>
#include <sys/clonefile.h>
#endif

struct keel_osfs_root {
    keel_osfs_t view;
    int64_t fd;
};

static void seed_close(int64_t fd) {
#if defined(_WIN32)
    keel_pal_fs_close(fd);
#else
    close((int)fd);
#endif
}

/* The compiler reads its inputs relative to an open directory capability. */
static int64_t seed_open(keel_osfs_t *fs, keel_path_view_t path, uint32_t mode) {
    if (!fs) return -KEEL_IO_CLOSED;
    if (!path.ptr || !path.len || path.ptr[0] == '/' || path.len >= 1024 ||
        memchr(path.ptr, 0, path.len) || memchr(path.ptr, '\\', path.len) ||
        memchr(path.ptr, ':', path.len)) return -KEEL_IO_INVALID_PATH;

    char relative[1024];
    memcpy(relative, path.ptr, path.len);
    relative[path.len] = 0;
    int64_t parent = fs->root->fd;
    for (char *name = relative; ; ) {
        char *slash = strchr(name, '/');
        if (slash) *slash = 0;
        int64_t next = -KEEL_IO_INVALID_PATH;
        if (*name && strcmp(name, "..") != 0) {
            next = keel_pal_fs_open_child(parent, name, slash ? PAL_FS_DIR : mode);
            if (next >= 0) {
                keel_pal_fs_info info;
                int status = keel_pal_fs_stat(next, NULL, &info);
                if (!status && (info.kind == 3 || (slash && info.kind != 2)))
                    status = KEEL_IO_PERMISSION_DENIED;
                if (status) {
                    seed_close(next);
                    next = -status;
                }
            }
        }
        if (parent != fs->root->fd) seed_close(parent);
        if (!slash || next < 0) return next;
        parent = next;
        name = slash + 1;
    }
}

static int64_t seed_read(int64_t fd, uint64_t offset, uint8_t *out, size_t size) {
    if (size > INT32_MAX) size = INT32_MAX;
#if defined(_WIN32)
    return keel_pal_fs_transfer(fd, (int64_t)offset, out, size, 0);
#else
    ssize_t n;
    do { n = pread((int)fd, out, size, (off_t)offset); } while (n < 0 && errno == EINTR);
    return n < 0 ? -keel_pal_fs_errno() : n;
#endif
}

static keel_io_err_t seed_read_at(keel_osfs_t *fs, keel_path_view_t path, uint64_t offset,
                                  uint8_t *out, size_t size, size_t *count) {
    *count = 0;
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
    if (offset > INT64_MAX || size > INT64_MAX - offset) return KEEL_IO_LIMIT_EXCEEDED;
    int64_t fd = seed_open(fs, path, PAL_FS_READ);
    if (fd < 0) return (keel_io_err_t)-fd;
    keel_pal_fs_info info;
    int status = keel_pal_fs_stat(fd, NULL, &info);
    if (!status && info.kind != 1) status = KEEL_IO_INVALID_PATH;
    if (!status && !out) {
        if (info.size <= size) *count = (size_t)info.size;
        else status = KEEL_IO_LIMIT_EXCEEDED;
    }
    while (!status && out && *count < size) {
        int64_t n = seed_read(fd, offset + *count, out + *count, size - *count);
        if (n <= 0) {
            status = (int)-n;
            break;
        }
        *count += (size_t)n;
    }
    seed_close(fd);
    return (keel_io_err_t)status;
}

static keel_io_err_t seed_read_bounded(void *ctx, const char *path_ptr, size_t path_len, uint8_t *out,
                                       size_t capacity, size_t *size) {
    keel_path_view_t path = {path_ptr, path_len};
    if (out) {
        size_t actual;
        keel_io_err_t status = seed_read_at(ctx, path, 0, NULL, capacity, &actual);
        if (status != KEEL_IO_OK) return status;
    }
    return seed_read_at(ctx, path, 0, out, capacity, size);
}
static keel_io_err_t write_unavailable(void *ctx, bool ro, const char *path_ptr, size_t path_len,
                                       const uint8_t *data, size_t size) {
    (void)ctx; (void)ro; (void)path_ptr; (void)path_len; (void)data; (void)size;
    return KEEL_IO_CLOSED;
}
static keel_io_err_t remove_unavailable(void *ctx, bool ro, const char *path_ptr, size_t path_len) {
    (void)ctx; (void)ro; (void)path_ptr; (void)path_len;
    return KEEL_IO_CLOSED;
}

int64_t keel_osfs_open_handle(const char *root, keel_io_err_t *status) {
    *status = KEEL_IO_PERMISSION_DENIED;
    if (!keel_cap_require(KEEL_CAP_FS_READ) && !keel_cap_require(KEEL_CAP_FS_WRITE)) return 0;
    if (!root || !*root) {
        *status = KEEL_IO_INVALID_PATH;
        return 0;
    }
    int64_t fd = keel_pal_fs_open_root(root);
    if (fd < 0) {
        *status = (keel_io_err_t)-fd;
        return 0;
    }
    keel_pal_fs_info info;
    int error = keel_pal_fs_stat(fd, NULL, &info);
    if (!error && info.kind != 2) error = KEEL_IO_INVALID_PATH;
    keel_osfs_root_t *owned = error ? NULL : malloc(sizeof(*owned));
    if (!owned) {
        seed_close(fd);
        *status = error ? (keel_io_err_t)error : KEEL_IO_OTHER;
        return 0;
    }
    owned->view.root = owned;
    owned->fd = fd;
    *status = KEEL_IO_OK;
    return (int64_t)(intptr_t)&owned->view;
}
keel_osfs_t *keel_osfs_acquire_handle(int64_t id) { return (keel_osfs_t *)(intptr_t)id; }
void keel_osfs_release_handle(keel_osfs_t *fs) { (void)fs; }
keel_fs_t keel_osfs_as_fs(keel_osfs_t *fs) {
    return (keel_fs_t){fs, true, seed_read_bounded, write_unavailable, remove_unavailable};
}
keel_io_err_t keel_osfs_read_at_bytes(int64_t fs, const char *path, size_t path_len,
                                      uint64_t offset, uint8_t *out, size_t size, size_t *count) {
    if (!count) return KEEL_IO_OTHER;
    return seed_read_at(keel_osfs_acquire_handle(fs), (keel_path_view_t){path, path_len},
                        offset, out, size, count);
}
keel_io_err_t keel_osfs_mkdir_all(keel_osfs_t *fs, keel_path_view_t path) {
    (void)fs; (void)path; return KEEL_IO_CLOSED;
}
keel_io_err_t keel_osfs_remove(keel_osfs_t *fs, keel_path_view_t path) {
    (void)fs; (void)path; return KEEL_IO_CLOSED;
}
keel_io_err_t keel_osfs_temp_dir(keel_osfs_t *fs, char *out, size_t capacity) {
    (void)fs; (void)out; (void)capacity; return KEEL_IO_CLOSED;
}
void keel_fs_os_destroy(int64_t fs) {
    keel_osfs_t *view = keel_osfs_acquire_handle(fs);
    if (view) {
        seed_close(view->root->fd);
        free(view->root);
    }
}
static int seed_kind(int64_t fs, const char *path) {
    if (!path || !keel_cap_require(KEEL_CAP_FS_READ)) return 0;
    int64_t fd = seed_open(keel_osfs_acquire_handle(fs), (keel_path_view_t){path, strlen(path)}, PAL_FS_STAT);
    if (fd < 0) return 0;
    keel_pal_fs_info info;
    int status = keel_pal_fs_stat(fd, NULL, &info);
    seed_close(fd);
    return status ? 0 : info.kind;
}
int64_t keel_fs_os_exists(int64_t fs, const char *path) { return seed_kind(fs, path) != 0; }
int64_t keel_fs_os_is_dir(int64_t fs, const char *path) { return seed_kind(fs, path) == 2; }
int64_t keel_fs_os_is_file(int64_t fs, const char *path) { return seed_kind(fs, path) == 1; }
const char *keel_fs_os_read_dir(int64_t fs, const char *path) {
    if (!path || !keel_cap_require(KEEL_CAP_FS_READ)) return "";
    int64_t fd = seed_open(keel_osfs_acquire_handle(fs), (keel_path_view_t){path, strlen(path)}, PAL_FS_DIR);
    if (fd < 0) return "";
    uintptr_t cursor = keel_pal_fs_scan(fd);
    seed_close(fd);
    if (!cursor) return "";

    char *names = NULL;
    size_t size = 0;
    int kind;
    const char *name;
    while ((name = keel_pal_fs_scan_next(cursor, &kind))) {
        if ((kind != 1 && kind != 2) || !strcmp(name, ".") || !strcmp(name, "..") ||
            strchr(name, '\n')) continue;
        size_t len = strlen(name);
        char *grown = realloc(names, size + len + 1);
        if (!grown) { kind = -1; break; }
        names = grown;
        if (size) names[size++] = '\n';
        memcpy(names + size, name, len);
        size += len;
    }
    keel_pal_fs_scan_close(cursor);
    char *result = kind >= 0 && size ? keel_rt_alloc_cstr(size) : NULL;
    if (result) {
        memcpy(result, names, size);
        result[size] = 0;
    }
    free(names);
    return result ? result : "";
}
int64_t keel_fs_os_rename(int64_t fs, const char *from, const char *to) {
    (void)fs; (void)from; (void)to; return KEEL_IO_CLOSED;
}
int64_t keel_fs_cache_crc32(int64_t bytes) { (void)bytes; return -1; }
int64_t keel_fs_os_cache_publish(int64_t fs, const char *path, const char *digest, int64_t bytes) {
    (void)fs; (void)path; (void)digest; (void)bytes; return KEEL_IO_CLOSED;
}
int64_t keel_fs_os_cache_sync_parent(int64_t fs, const char *path) {
    (void)fs; (void)path; return KEEL_IO_CLOSED;
}
int64_t keel_fs_os_materialize(int64_t from, const char *source, int64_t to, const char *path,
                               int64_t limit, int64_t mode) {
    (void)from; (void)source; (void)to; (void)path; (void)limit; (void)mode; return -1;
}
int64_t keel_fs_os_cache_lock(int64_t fs, const char *path, int64_t exclusive) {
    (void)fs; (void)path; (void)exclusive; return 0;
}
void keel_fs_os_cache_touch(int64_t fs, const char *path, int64_t debounce) {
    (void)fs; (void)path; (void)debounce;
}
int64_t keel_fs_os_cache_available(int64_t fs) { (void)fs; return -1; }

int32_t keel_host_hard_link(const char *source, const char *destination) {
#if defined(_WIN32)
    return CreateHardLinkA(destination, source, NULL) ? 0 : -1;
#else
    return link(source, destination);
#endif
}
int32_t keel_host_clonefile(const char *source, const char *destination, int32_t flags) {
#if defined(__APPLE__)
    return clonefile(source, destination, (uint32_t)flags);
#else
    (void)source; (void)destination; (void)flags; return -1;
#endif
}
int32_t keel_host_file_fileno(int64_t file) {
#if defined(_WIN32)
    return _fileno((FILE *)(intptr_t)file);
#else
    return fileno((FILE *)(intptr_t)file);
#endif
}
int64_t keel_host_pwrite(int32_t fd, const uint8_t *bytes, size_t count, int64_t offset) {
#if defined(_WIN32)
    (void)fd; (void)bytes; (void)count; (void)offset; return -1;
#else
    return pwrite(fd, bytes, count, offset);
#endif
}
int32_t keel_host_fsync(int32_t fd) {
#if defined(_WIN32)
    return _commit(fd);
#else
    return fsync(fd);
#endif
}
int32_t keel_host_lstat_raw(const char *path, keel_host_stat *output) {
#if defined(_WIN32)
    (void)path; (void)output;
    errno = ENOSYS;
    return -1;
#else
    keel_pal_fs_info info;
    if (keel_pal_fs_stat(-1, path, &info)) return -1;
    *output = (keel_host_stat){info.device, info.inode, (int64_t)info.size,
        info.mtime_ns, info.ctime_ns, info.mode};
    return 0;
#endif
}
#if defined(__linux__)
extern unsigned char *SHA256(const unsigned char *data, size_t len, unsigned char *out);
#endif
uint8_t *keel_host_sha256(const uint8_t *data, uint32_t length, uint8_t *output) {
#if defined(__APPLE__)
    return CC_SHA256(data, length, output);
#elif defined(__linux__)
    return SHA256(data, (size_t)length, output);
#else
    (void)data; (void)length; (void)output; return NULL;
#endif
}
