/* Compatibility for the checked-in portable compiler seed. The seed imports
 * the legacy FS and cache ABI before it can compile the native Kova runtime.
 * These entry points belong exclusively to the private bootstrap link. */
#include "kova_pal_fs.h"
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_fs.h"
#include "kova/runtime/rt_host_os.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_mem.h"
#include "kova/runtime/rt_os_crypto.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <io.h>
#include <windows.h>
#else
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#endif
#if defined(__APPLE__)
#include <sys/clonefile.h>
#endif

struct keel_osfs_root {
    keel_osfs_t view;
    int64_t fd;
};

keel_io_err_t keel_path_validate(keel_path_view_t pv) {
    if (!pv.ptr || pv.len == 0 || memchr(pv.ptr, 0, pv.len)) return KEEL_IO_INVALID_PATH;
    return KEEL_IO_OK;
}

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
static int64_t seed_open_parent_dir(keel_osfs_t *fs, const char *path, size_t len,
                                    char base_out[1024], int create_dirs);
static void seed_remove_tree(int64_t parent, const char *name);

static keel_io_err_t seed_write_atomic(void *ctx, bool ro, const char *path_ptr, size_t path_len,
                                       const uint8_t *data, size_t size) {
    if (ro) return KEEL_IO_PERMISSION_DENIED;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    keel_osfs_t *view = (keel_osfs_t *)ctx;
    if (!view || !view->root) return KEEL_IO_CLOSED;
    if (size > 0 && !data) return KEEL_IO_OTHER;
    char leaf[1024], stage[64];
    int64_t parent = seed_open_parent_dir(view, path_ptr, path_len, leaf, 1);
    if (parent < 0) return (keel_io_err_t)-parent;
    uint64_t nonce = 0;
    if (keel_crypto_random_bytes((uint8_t *)&nonce, sizeof(nonce))) {
        if (parent != view->root->fd) seed_close(parent);
        return KEEL_IO_OTHER;
    }
    int64_t fd = -KEEL_IO_WOULD_BLOCK;
    for (unsigned i = 0; i < 16 && fd == -KEEL_IO_WOULD_BLOCK; ++i) {
        snprintf(stage, sizeof(stage), ".seed-w-%016llx-%u.tmp", (unsigned long long)nonce, i);
        if (strcmp(stage, leaf) == 0) continue;
        fd = keel_pal_fs_open_child(parent, stage, PAL_FS_WRITE | PAL_FS_CREATE | PAL_FS_EXCLUSIVE);
    }
    int status = fd < 0 ? (int)-fd : KEEL_IO_OK;
    for (size_t pos = 0; !status && pos < size;) {
        size_t chunk = size - pos > INT32_MAX ? INT32_MAX : (size - pos);
#if defined(_WIN32)
        int64_t n = keel_pal_fs_transfer(fd, (int64_t)pos, (void *)(data + pos), chunk, 1);
#else
        ssize_t n = write((int)fd, data + pos, chunk);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) n = -keel_pal_fs_errno();
#endif
        if (n <= 0) status = n ? (int)-n : KEEL_IO_OTHER;
        else pos += (size_t)n;
    }
    if (fd >= 0) {
#if defined(_WIN32)
        if (!status) status = keel_pal_fs_rename(fd, parent, stage, parent, leaf, true);
        if (status) keel_pal_fs_unlink(fd, parent, stage, false);
#else
        if (!status && renameat((int)parent, stage, (int)parent, leaf)) status = keel_pal_fs_errno();
        if (status) unlinkat((int)parent, stage, 0);
#endif
        seed_close(fd);
    }
    if (parent != view->root->fd) seed_close(parent);
    return (keel_io_err_t)status;
}

static keel_io_err_t seed_remove_entry(void *ctx, bool ro, const char *path_ptr, size_t path_len) {
    if (ro) return KEEL_IO_PERMISSION_DENIED;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    keel_osfs_t *view = (keel_osfs_t *)ctx;
    if (!view || !view->root) return KEEL_IO_CLOSED;
    char leaf[1024];
    int64_t parent = seed_open_parent_dir(view, path_ptr, path_len, leaf, 0);
    if (parent < 0) return (keel_io_err_t)-parent;
    seed_remove_tree(parent, leaf);
    if (parent != view->root->fd) seed_close(parent);
    return KEEL_IO_OK;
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
    return (keel_fs_t){fs, false, seed_read_bounded, seed_write_atomic, seed_remove_entry};
}
keel_io_err_t keel_osfs_write_atomic_nofsync(keel_osfs_t *fs, const char *path_ptr, size_t path_len,
                                             const uint8_t *data, size_t len) {
    return seed_write_atomic(fs, false, path_ptr, path_len, data, len);
}
keel_io_err_t keel_osfs_read_at_bytes(int64_t fs, const char *path, size_t path_len,
                                      uint64_t offset, uint8_t *out, size_t size, size_t *count) {
    if (!count) return KEEL_IO_OTHER;
    return seed_read_at(keel_osfs_acquire_handle(fs), (keel_path_view_t){path, path_len},
                        offset, out, size, count);
}
int64_t keel_osfs_open_read_info(int64_t fs, const char *path, size_t path_len,
                                 int64_t max_bytes, uint64_t *size_out) {
    if (max_bytes < 0) return -KEEL_IO_LIMIT_EXCEEDED;
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return -KEEL_IO_PERMISSION_DENIED;
    int64_t fd = seed_open(keel_osfs_acquire_handle(fs), (keel_path_view_t){path, path_len}, PAL_FS_READ);
    if (fd < 0) return fd;
    keel_pal_fs_info info;
    int status = keel_pal_fs_stat(fd, NULL, &info);
    if (!status && info.kind != 1) status = KEEL_IO_INVALID_PATH;
    if (!status && info.size > (uint64_t)max_bytes) status = KEEL_IO_LIMIT_EXCEEDED;
    if (status) {
        seed_close(fd);
        return -status;
    }
    if (size_out) *size_out = info.size;
    return fd;
}
int64_t keel_osfs_read_fd(int64_t fd, int64_t offset, void *data, size_t size) {
    if (size == 0) return 0;
    if (!data) return -KEEL_IO_OTHER;
    if (offset < 0) return -KEEL_IO_LIMIT_EXCEEDED;
    return seed_read(fd, (uint64_t)offset, (uint8_t *)data, size);
}
void keel_osfs_close_fd(int64_t fd) { seed_close(fd); }
static int64_t seed_open_parent_dir(keel_osfs_t *fs, const char *path, size_t len,
                                    char base_out[1024], int create_dirs) {
    if (!fs || !path || !len || path[0] == '/' || len >= 1024 ||
        memchr(path, 0, len) || memchr(path, '\\', len) || memchr(path, ':', len)) {
        return -KEEL_IO_INVALID_PATH;
    }
    char rel[1024];
    memcpy(rel, path, len);
    rel[len] = 0;
    int64_t parent = fs->root->fd;
    char *cur = rel;
    for (;;) {
        char *slash = strchr(cur, '/');
        if (!slash) {
            if (!*cur || strcmp(cur, ".") == 0 || strcmp(cur, "..") == 0) {
                if (parent != fs->root->fd) seed_close(parent);
                return -KEEL_IO_INVALID_PATH;
            }
            strcpy(base_out, cur);
            return parent;
        }
        *slash = 0;
        if (!*cur || strcmp(cur, "..") == 0) {
            if (parent != fs->root->fd) seed_close(parent);
            return -KEEL_IO_INVALID_PATH;
        }
        if (strcmp(cur, ".") == 0) {
            cur = slash + 1;
            continue;
        }
        int64_t next = keel_pal_fs_open_child(parent, cur, PAL_FS_DIR);
        if (next < 0 && create_dirs) {
#if defined(_WIN32)
            int mk = keel_pal_fs_mkdir(parent, cur);
#else
            int mk = (mkdirat((int)parent, cur, 0755) == 0 || errno == EEXIST) ? 0 : keel_pal_fs_errno();
#endif
            if (mk == 0) next = keel_pal_fs_open_child(parent, cur, PAL_FS_DIR);
        }
        if (parent != fs->root->fd) seed_close(parent);
        if (next < 0) return next;
        parent = next;
        cur = slash + 1;
    }
}

static void seed_remove_tree(int64_t parent, const char *name) {
#if defined(_WIN32)
    int64_t child = keel_pal_fs_open_child(parent, name, PAL_FS_DIR);
    if (child >= 0) {
        uintptr_t cursor = keel_pal_fs_scan(child);
        if (cursor) {
            int kind = 0;
            const char *entry;
            while ((entry = keel_pal_fs_scan_next(cursor, &kind))) {
                if (strcmp(entry, ".") == 0 || strcmp(entry, "..") == 0) continue;
                seed_remove_tree(child, entry);
            }
            keel_pal_fs_scan_close(cursor);
        }
        (void)keel_pal_fs_unlink(child, parent, name, true);
        seed_close(child);
    } else {
        int64_t f = keel_pal_fs_open_child(parent, name, PAL_FS_DELETE);
        if (f >= 0) {
            (void)keel_pal_fs_unlink(f, parent, name, false);
            seed_close(f);
        }
    }
#else
    if (unlinkat((int)parent, name, 0) == 0) return;
    if (errno == ENOENT) return;
    int64_t child = keel_pal_fs_open_child(parent, name, PAL_FS_DIR);
    if (child >= 0) {
        uintptr_t cursor = keel_pal_fs_scan(child);
        if (cursor) {
            int kind = 0;
            const char *entry;
            while ((entry = keel_pal_fs_scan_next(cursor, &kind))) {
                if (strcmp(entry, ".") == 0 || strcmp(entry, "..") == 0) continue;
                seed_remove_tree(child, entry);
            }
            keel_pal_fs_scan_close(cursor);
        }
        seed_close(child);
    }
    (void)unlinkat((int)parent, name, AT_REMOVEDIR);
#endif
}

keel_io_err_t keel_osfs_mkdir_all(keel_osfs_t *fs, keel_path_view_t path) {
    if (!fs) return KEEL_IO_CLOSED;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    char base[1024];
    int64_t parent = seed_open_parent_dir(fs, path.ptr, path.len, base, 1);
    if (parent < 0) return (keel_io_err_t)-parent;
#if defined(_WIN32)
    int status = keel_pal_fs_mkdir(parent, base);
    if (status == KEEL_IO_WOULD_BLOCK) status = 0;
#else
    int status = (mkdirat((int)parent, base, 0755) == 0 || errno == EEXIST) ? 0 : keel_pal_fs_errno();
#endif
    if (parent != fs->root->fd) seed_close(parent);
    return (keel_io_err_t)status;
}
keel_io_err_t keel_osfs_remove(keel_osfs_t *fs, keel_path_view_t path) {
    if (!fs) return KEEL_IO_CLOSED;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    char base[1024];
    int64_t parent = seed_open_parent_dir(fs, path.ptr, path.len, base, 0);
    if (parent < 0) return (keel_io_err_t)-parent;
    seed_remove_tree(parent, base);
    if (parent != fs->root->fd) seed_close(parent);
    return KEEL_IO_OK;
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
/* The private bootstrap compiler never runs source migrations. */
uintptr_t keel_fs_os_snapshot(int64_t fs, const char *path) {
    (void)fs; (void)path;
    return 0;
}
void keel_fs_os_snapshot_drop(uintptr_t snapshot) { (void)snapshot; }
int64_t keel_fs_os_snapshot_field(uintptr_t snapshot, int32_t field) {
    (void)snapshot; (void)field;
    return -1;
}
int32_t keel_fs_os_replace_checked(int64_t fs, const char *path, uintptr_t snapshot,
                                   const char *expected, const char *replacement) {
    (void)fs; (void)path; (void)snapshot; (void)expected; (void)replacement;
    return PAL_FS_UNSUPPORTED;
}
int32_t keel_fs_os_kind_status(int64_t fs, const char *path) {
    (void)fs; (void)path;
    return -PAL_FS_UNSUPPORTED;
}
int32_t keel_fs_os_create_atomic(int64_t fs, const char *path, const char *content,
                                 uintptr_t *snapshot_out) {
    (void)fs; (void)path; (void)content;
    if (snapshot_out) *snapshot_out = 0;
    return PAL_FS_UNSUPPORTED;
}
int32_t keel_fs_os_remove_checked(int64_t fs, const char *path, uintptr_t snapshot,
                                  const char *expected) {
    (void)fs; (void)path; (void)snapshot; (void)expected;
    return PAL_FS_UNSUPPORTED;
}
int32_t keel_fs_os_remove_checked_report(int64_t fs, const char *path, uintptr_t snapshot,
                                         const char *expected, char *quarantine_out, size_t quarantine_cap) {
    (void)fs; (void)path; (void)snapshot; (void)expected;
    if (quarantine_out && quarantine_cap > 0) quarantine_out[0] = 0;
    return PAL_FS_UNSUPPORTED;
}
int32_t keel_fs_os_publish_staged(int64_t fs, const char *stage_path, const char *target_path,
                                  uintptr_t stage_snap, uintptr_t target_snap,
                                  const char *expected_before, const char *expected_after) {
    (void)fs; (void)stage_path; (void)target_path; (void)stage_snap; (void)target_snap;
    (void)expected_before; (void)expected_after;
    return PAL_FS_UNSUPPORTED;
}
int32_t keel_fs_os_sync_parent_durable(int64_t fs, const char *path) {
    (void)fs; (void)path;
    return PAL_FS_UNSUPPORTED;
}

static int64_t seed_open_parent(keel_osfs_t *fs, const char *path, char *buf, size_t cap, const char **leaf_out) {
    size_t len = path ? strlen(path) : 0;
    if (!fs || !path || !len || path[0] == '/' || len >= cap ||
        memchr(path, 0, len) || memchr(path, '\\', len) || memchr(path, ':', len)) {
        return -KEEL_IO_INVALID_PATH;
    }
    memcpy(buf, path, len + 1);
    char *slash = strrchr(buf, '/');
    if (!slash) {
        if (!*buf || strcmp(buf, ".") == 0 || strcmp(buf, "..") == 0) {
            return -KEEL_IO_INVALID_PATH;
        }
        *leaf_out = buf;
        return fs->root->fd;
    }
    *slash = 0;
    *leaf_out = slash + 1;
    if (!**leaf_out || strcmp(*leaf_out, ".") == 0 || strcmp(*leaf_out, "..") == 0) {
        return -KEEL_IO_INVALID_PATH;
    }
    return seed_open(fs, (keel_path_view_t){buf, strlen(buf)}, PAL_FS_DIR);
}

int64_t keel_fs_os_rename(int64_t fs, const char *from, const char *to) {
    if (!from || !to || !keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    keel_osfs_t *view = keel_osfs_acquire_handle(fs);
    if (!view) return KEEL_IO_CLOSED;
    char from_buf[1024], to_buf[1024];
    const char *from_leaf = NULL, *to_leaf = NULL;
    int64_t src_dir = seed_open_parent(view, from, from_buf, sizeof(from_buf), &from_leaf);
    if (src_dir < 0) return -src_dir;
    int64_t dst_dir = seed_open_parent(view, to, to_buf, sizeof(to_buf), &to_leaf);
    if (dst_dir < 0) {
        if (src_dir != view->root->fd) seed_close(src_dir);
        return -dst_dir;
    }
#if defined(_WIN32)
    int64_t file = keel_pal_fs_open_child(src_dir, from_leaf, PAL_FS_READ | PAL_FS_DELETE);
    int st = file < 0 ? (int)(-file) : keel_pal_fs_rename(file, src_dir, from_leaf, dst_dir, to_leaf, false);
    if (file >= 0) seed_close(file);
#else
    int st = renameat((int)src_dir, from_leaf, (int)dst_dir, to_leaf) == 0 ? KEEL_IO_OK : keel_pal_fs_errno();
#endif
    if (src_dir != view->root->fd) seed_close(src_dir);
    if (dst_dir != view->root->fd) seed_close(dst_dir);
    return st;
}
int64_t keel_fs_cache_crc32(int64_t bytes) { (void)bytes; return -1; }
int64_t keel_fs_os_cache_publish(int64_t fs, const char *path, const char *digest, int64_t bytes) {
    /* The seed's generic FS view is read-only. Keep publication confined to
     * one pinned parent and never expose a partially written cache entry. */
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!digest || strlen(digest) != 64 || strspn(digest, "0123456789abcdef") != 64)
        return KEEL_IO_INVALID_PATH;
    keel_osfs_t *view = keel_osfs_acquire_handle(fs);
    if (!view) return KEEL_IO_CLOSED;
    if (!bytes) return KEEL_IO_OTHER;
    int64_t len = keel_bytes_len(bytes);
    char *data = keel_bytes_data(bytes);
    if (len < 0 || (len && !data)) return KEEL_IO_OTHER;
    uint64_t nonce;
    if (keel_crypto_random_bytes((uint8_t*)&nonce, sizeof(nonce))) return KEEL_IO_OTHER;
    char buf[1024], stage[48];
    const char *leaf;
    int64_t parent = seed_open_parent(view, path, buf, sizeof(buf), &leaf);
    if (parent < 0) return -parent;
    int64_t fd = -KEEL_IO_WOULD_BLOCK;
    for (unsigned i = 0; i < 16 && fd == -KEEL_IO_WOULD_BLOCK; ++i) {
        snprintf(stage, sizeof(stage), ".seed-%016llx-%u.tmp", (unsigned long long)nonce, i);
        if (strcmp(stage, leaf) == 0) continue;
        fd = keel_pal_fs_open_child(parent, stage, PAL_FS_WRITE | PAL_FS_CREATE | PAL_FS_EXCLUSIVE);
    }
    int status = fd < 0 ? (int)-fd : KEEL_IO_OK;
    for (int64_t pos = 0; !status && pos < len;) {
        size_t size = len - pos > INT32_MAX ? INT32_MAX : (size_t)(len - pos);
#if defined(_WIN32)
        int64_t n = keel_pal_fs_transfer(fd, pos, data + pos, size, 1);
#else
        ssize_t n = write((int)fd, data + pos, size);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) n = -keel_pal_fs_errno();
#endif
        if (n <= 0) status = n ? (int)-n : KEEL_IO_OTHER;
        else pos += n;
    }
    const char *sync = getenv("KEEL_CAS_DURABLE_FSYNC");
    bool durable = sync && strcmp(sync, "1") == 0;
    if (fd >= 0) {
        if (!status && durable) status = keel_pal_fs_sync(fd, 0);
#if defined(_WIN32)
        if (!status) status = keel_pal_fs_rename(fd, parent, stage, parent, leaf, true);
        if (status) keel_pal_fs_unlink(fd, parent, stage, false);
        else status = keel_pal_fs_chmod(fd, 0444);
#else
        if (!status && fchmod((int)fd, 0444)) status = keel_pal_fs_errno();
        if (!status && renameat((int)parent, stage, (int)parent, leaf)) status = keel_pal_fs_errno();
        if (status) unlinkat((int)parent, stage, 0);
#endif
        seed_close(fd);
        if (!status && durable) status = keel_pal_fs_sync(parent, 3);
    }
    if (parent != view->root->fd) seed_close(parent);
    return status;
}
int64_t keel_fs_os_cache_sync_parent(int64_t fs, const char *path) {
    if (!path) return KEEL_IO_INVALID_PATH;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    const char *durable = getenv("KEEL_CAS_DURABLE_FSYNC");
    if (!durable || durable[0] != '1' || durable[1] != '\0') return KEEL_IO_OK;
    keel_osfs_t *view = keel_osfs_acquire_handle(fs);
    if (!view || !view->root) return KEEL_IO_CLOSED;
    size_t len = strlen(path);
    if (!len || len >= 1024) return KEEL_IO_INVALID_PATH;
    const char *slash = strrchr(path, '/');
    int64_t parent = view->root->fd;
    if (slash) {
        size_t plen = (size_t)(slash - path);
        if (!plen) return KEEL_IO_INVALID_PATH;
        parent = seed_open(view, (keel_path_view_t){path, plen}, PAL_FS_DIR);
        if (parent < 0) return -parent;
    }
    int rc = keel_pal_fs_sync(parent, 3);
    if (parent != view->root->fd) seed_close(parent);
    return rc;
}
int64_t keel_fs_os_materialize(int64_t from, const char *source, int64_t to, const char *path,
                               int64_t limit, int64_t mode) {
    (void)from; (void)source; (void)to; (void)path; (void)limit; (void)mode; return -1;
}
int64_t keel_fs_os_cache_lock(int64_t fs, const char *path, int64_t exclusive) {
    if (!path || !keel_cap_require(KEEL_CAP_FS_WRITE)) return 0;
    int64_t fd = seed_open(keel_osfs_acquire_handle(fs), (keel_path_view_t){path, strlen(path)},
                           PAL_FS_READ | PAL_FS_WRITE | PAL_FS_CREATE | PAL_FS_LOCK);
    if (fd < 0) return 0;
#if defined(_WIN32)
    if (keel_pal_fs_lock(fd, exclusive ? 1 : 0) == 0) return fd;
#else
    int res;
    do {
        res = flock((int)fd, (exclusive ? LOCK_EX : LOCK_SH) | LOCK_NB);
    } while (res != 0 && errno == EINTR);
    if (res == 0) return fd + 1;
#endif
    seed_close(fd);
    return 0;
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
    keel_pal_fs_info info;
    if (keel_pal_fs_stat(-1, path, &info)) return -1;
    *output = (keel_host_stat){info.device, info.inode, (int64_t)info.size,
        info.mtime_ns, info.ctime_ns, info.mode};
    return 0;
}
static uint32_t seed_sha_rotr(uint32_t value, uint32_t bits) {
    return (value >> bits) | (value << (32u - bits));
}

uint8_t *keel_host_sha256(const uint8_t *data, uint32_t length, uint8_t *output) {
    static const uint32_t k[64] = {
        0x428a2f98u,0x71374491u,0xb5c0fbcfu,0xe9b5dba5u,0x3956c25bu,0x59f111f1u,0x923f82a4u,0xab1c5ed5u,
        0xd807aa98u,0x12835b01u,0x243185beu,0x550c7dc3u,0x72be5d74u,0x80deb1feu,0x9bdc06a7u,0xc19bf174u,
        0xe49b69c1u,0xefbe4786u,0x0fc19dc6u,0x240ca1ccu,0x2de92c6fu,0x4a7484aau,0x5cb0a9dcu,0x76f988dau,
        0x983e5152u,0xa831c66du,0xb00327c8u,0xbf597fc7u,0xc6e00bf3u,0xd5a79147u,0x06ca6351u,0x14292967u,
        0x27b70a85u,0x2e1b2138u,0x4d2c6dfcu,0x53380d13u,0x650a7354u,0x766a0abbu,0x81c2c92eu,0x92722c85u,
        0xa2bfe8a1u,0xa81a664bu,0xc24b8b70u,0xc76c51a3u,0xd192e819u,0xd6990624u,0xf40e3585u,0x106aa070u,
        0x19a4c116u,0x1e376c08u,0x2748774cu,0x34b0bcb5u,0x391c0cb3u,0x4ed8aa4au,0x5b9cca4fu,0x682e6ff3u,
        0x748f82eeu,0x78a5636fu,0x84c87814u,0x8cc70208u,0x90befffau,0xa4506cebu,0xbef9a3f7u,0xc67178f2u
    };
    uint32_t h[8] = {0x6a09e667u,0xbb67ae85u,0x3c6ef372u,0xa54ff53au,
                     0x510e527fu,0x9b05688cu,0x1f83d9abu,0x5be0cd19u};
    uint64_t bit_length = (uint64_t)length * 8u;
    uint64_t blocks = ((uint64_t)length + 9u + 63u) / 64u;
    for (uint64_t block = 0; block < blocks; ++block) {
        uint8_t chunk[64] = {0};
        uint64_t offset = block * 64u;
        uint64_t remaining = (uint64_t)length > offset ? (uint64_t)length - offset : 0;
        uint64_t copied = remaining > 64u ? 64u : remaining;
        if (copied) memcpy(chunk, data + offset, copied);
        if ((uint64_t)length >= offset && (uint64_t)length - offset < 64u)
            chunk[(uint64_t)length - offset] = 0x80u;
        if (block + 1u == blocks) {
            for (uint32_t i = 0; i < 8u; ++i) chunk[56u + i] = (uint8_t)(bit_length >> (56u - 8u * i));
        }
        uint32_t w[64];
        for (uint32_t i = 0; i < 16u; ++i)
            w[i] = ((uint32_t)chunk[4u*i] << 24) | ((uint32_t)chunk[4u*i+1] << 16) |
                   ((uint32_t)chunk[4u*i+2] << 8) | chunk[4u*i+3];
        for (uint32_t i = 16u; i < 64u; ++i) {
            uint32_t s0 = seed_sha_rotr(w[i-15], 7) ^ seed_sha_rotr(w[i-15], 18) ^ (w[i-15] >> 3);
            uint32_t s1 = seed_sha_rotr(w[i-2], 17) ^ seed_sha_rotr(w[i-2], 19) ^ (w[i-2] >> 10);
            w[i] = w[i-16] + s0 + w[i-7] + s1;
        }
        uint32_t a=h[0], b=h[1], c=h[2], d=h[3], e=h[4], f=h[5], g=h[6], x=h[7];
        for (uint32_t i = 0; i < 64u; ++i) {
            uint32_t s1=seed_sha_rotr(e,6)^seed_sha_rotr(e,11)^seed_sha_rotr(e,25);
            uint32_t ch=(e&f)^((~e)&g), t1=x+s1+ch+k[i]+w[i];
            uint32_t s0=seed_sha_rotr(a,2)^seed_sha_rotr(a,13)^seed_sha_rotr(a,22);
            uint32_t maj=(a&b)^(a&c)^(b&c), t2=s0+maj;
            x=g; g=f; f=e; e=d+t1; d=c; c=b; b=a; a=t1+t2;
        }
        h[0]+=a; h[1]+=b; h[2]+=c; h[3]+=d; h[4]+=e; h[5]+=f; h[6]+=g; h[7]+=x;
    }
    for (uint32_t i = 0; i < 8u; ++i) {
        output[4u*i] = (uint8_t)(h[i] >> 24); output[4u*i+1] = (uint8_t)(h[i] >> 16);
        output[4u*i+2] = (uint8_t)(h[i] >> 8); output[4u*i+3] = (uint8_t)h[i];
    }
    return output;
}
