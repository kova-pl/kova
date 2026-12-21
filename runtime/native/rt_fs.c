#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_types.h"
#include "kova_pal_fs.h"

#include <stdlib.h>
#include <string.h>
#if !defined(_WIN32)
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

/* Native string and byte adapters for capability-scoped OS filesystems. */
static KEEL_THREAD_LOCAL keel_io_err_t fs_os_error;

static keel_path_view_t cstr_path(const char* path) {
    return (keel_path_view_t){.ptr = path, .len = path ? strlen(path) : 0};
}

int64_t keel_fs_os_open(const char* root) {
    return keel_osfs_open_handle(root, &fs_os_error);
}

int64_t keel_fs_os_mkdir_all(int64_t fs, const char* path) {
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_io_err_t result = keel_osfs_mkdir_all(handle, cstr_path(path));
    keel_osfs_release_handle(handle);
    return result;
}

const char* keel_fs_os_temp_dir(int64_t fs) {
    const size_t capacity = 64;
    char* name = keel_rt_alloc_cstr(capacity - 1);
    if (!name) {
        fs_os_error = KEEL_IO_OTHER;
        return "";
    }
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    fs_os_error = keel_osfs_temp_dir(handle, name, capacity);
    keel_osfs_release_handle(handle);
    if (fs_os_error == KEEL_IO_OK) return name;
    if (!keel_mem_has_scoped_arena()) free(name);
    return "";
}

int64_t keel_fs_os_write_atomic(int64_t fs, const char* path, const char* content) {
    if (!fs) return KEEL_IO_CLOSED;
    if (!content) return KEEL_IO_OTHER;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_fs_t view = keel_osfs_as_fs(handle);
    keel_path_view_t name = cstr_path(path);
    keel_io_err_t result = view.write_atomic(view.ctx, view.read_only, name.ptr, name.len,
                                            (const uint8_t*)content, strlen(content));
    keel_osfs_release_handle(handle);
    return result;
}

int64_t keel_fs_os_write_bytes_atomic(int64_t fs, const char* path, int64_t bytes_handle) {
    if (!fs) return KEEL_IO_CLOSED;
    if (!path) return KEEL_IO_INVALID_PATH;
    if (!bytes_handle) return KEEL_IO_OTHER;
    const uint8_t* data = (const uint8_t*)keel_bytes_data(bytes_handle);
    int64_t len = keel_bytes_len(bytes_handle);
    if (len < 0 || (!data && len > 0)) return KEEL_IO_OTHER;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_fs_t view = keel_osfs_as_fs(handle);
    keel_path_view_t name = cstr_path(path);
    keel_io_err_t result = view.write_atomic(view.ctx, view.read_only, name.ptr, name.len, data, (size_t)len);
    keel_osfs_release_handle(handle);
    return result;
}

static const char* osfs_read_string(keel_osfs_t* fs, const char* path, size_t limit) {
    keel_fs_t view = keel_osfs_as_fs(fs);
    keel_path_view_t name = cstr_path(path);
    size_t capacity;
    fs_os_error = view.read_bounded(view.ctx, name.ptr, name.len, NULL, limit, &capacity);
    if (fs_os_error != KEEL_IO_OK) return "";

    /* A file can grow after the size probe. Retry within the caller's bound,
     * keeping each actual read on a single open file. */
    for (;;) {
        char* data = keel_rt_alloc_cstr(capacity);
        if (!data) {
            fs_os_error = KEEL_IO_OTHER;
            return "";
        }
        size_t length;
        fs_os_error = view.read_bounded(view.ctx, name.ptr, name.len, (uint8_t*)data, capacity, &length);
        if (fs_os_error == KEEL_IO_OK) {
            /* Keel's native String representation ends at its first NUL. */
            if (memchr(data, '\0', length) || !keel_utf8_validate((const uint8_t*)data, length))
                fs_os_error = KEEL_IO_INVALID_DATA;
            else if (length) {
                data[length] = '\0';
                return data;
            }
        }
        if (!keel_mem_has_scoped_arena()) free(data);
        if (fs_os_error != KEEL_IO_LIMIT_EXCEEDED || capacity == limit) return "";
        size_t growth = capacity ? capacity : 1;
        capacity += growth < limit - capacity ? growth : limit - capacity;
    }
}

const char* keel_fs_os_read_string(int64_t fs, const char* path, int64_t max_bytes) {
    if (!fs) {
        fs_os_error = KEEL_IO_CLOSED;
        return "";
    }
    if (max_bytes < 0 || (uint64_t)max_bytes >= SIZE_MAX) {
        fs_os_error = KEEL_IO_LIMIT_EXCEEDED;
        return "";
    }
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    const char* result = osfs_read_string(handle, path, (size_t)max_bytes);
    keel_osfs_release_handle(handle);
    return result;
}

int64_t keel_fs_os_remove(int64_t fs, const char* path) {
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_io_err_t result = keel_osfs_remove(handle, cstr_path(path));
    keel_osfs_release_handle(handle);
    return result;
}

int64_t keel_fs_os_last_err(void) {
    return fs_os_error;
}

/* Matches rt.fs.beneath.Root layout in runtime/fs/beneath.kova. */
struct keel_osfs_root {
    int64_t handle;
    const char* canonical;
    uint64_t device;
};

static void osfs_close_fd(int64_t fd) {
    if (fd < 0) return;
#if defined(_WIN32)
    (void)keel_pal_fs_close(fd);
#else
    (void)close((int)fd);
#endif
}

static bool osfs_path_beneath(const struct keel_osfs_root* root, int64_t fd) {
#if defined(__APPLE__)
    if (!root || !root->canonical) return true;
    char path[1024];
    if (keel_pal_fs_getpath(fd, path) != KEEL_IO_OK) return false;
    size_t root_len = strlen(root->canonical);
    if (root_len == 0) return false;
    if (strncmp(path, root->canonical, root_len) != 0) return false;
    char sep = path[root_len];
    return sep == '\0' || sep == '/' || root->canonical[root_len - 1] == '/';
#else
    (void)root;
    (void)fd;
    return true;
#endif
}

static int osfs_unlink_at(int64_t parent, const char* name, bool directory) {
#if defined(_WIN32)
    return keel_pal_fs_unlink(-1, parent, name, directory);
#else
    int rc;
    do {
        rc = unlinkat((int)parent, name, directory ? AT_REMOVEDIR : 0);
    } while (rc != 0 && errno == EINTR);
    return rc == 0 ? KEEL_IO_OK : keel_pal_fs_errno();
#endif
}

/* Walk a validated relative path beneath root and return the confined parent
 * directory descriptor and leaf component. When allow_root_dot is true and
 * path normalizes to ".", out_leaf is set to NULL and out_parent to root->handle. */
static keel_io_err_t osfs_walk_parent(const struct keel_osfs_root* root, const char* path,
                                      bool allow_root_dot, int64_t* out_parent,
                                      bool* out_parent_owned, char** out_copy,
                                      const char** out_leaf) {
    *out_parent = -1;
    *out_parent_owned = false;
    *out_copy = NULL;
    *out_leaf = NULL;

    if (!root) return KEEL_IO_CLOSED;
    if (!path) return KEEL_IO_INVALID_PATH;
    keel_path_view_t pv = cstr_path(path);
    keel_io_err_t valid = keel_path_validate(pv);
    if (valid != KEEL_IO_OK) return valid;

    char* copy = malloc(pv.len + 1);
    if (!copy) return KEEL_IO_OTHER;

    /* Split normalized components in place (NUL-separated). */
    size_t comp_cap = 16;
    const char** comps = malloc(comp_cap * sizeof(*comps));
    if (!comps) {
        free(copy);
        return KEEL_IO_OTHER;
    }

    size_t count = 0;
    size_t written = 0;
    size_t start = 0;
    while (start < pv.len) {
        size_t end = start;
        while (end < pv.len) {
            unsigned char b = (unsigned char)pv.ptr[end];
            if (b == '/') break;
            if (b == '\\' || b == ':') {
                free(comps);
                free(copy);
                return KEEL_IO_INVALID_PATH;
            }
            ++end;
        }
        size_t seg_len = end - start;
        if (seg_len > 0 && !(seg_len == 1 && pv.ptr[start] == '.')) {
            if (seg_len == 2 && pv.ptr[start] == '.' && pv.ptr[start + 1] == '.') {
                free(comps);
                free(copy);
                return KEEL_IO_INVALID_PATH;
            }
            if (count == comp_cap) {
                size_t next_cap = comp_cap * 2;
                const char** grown = realloc(comps, next_cap * sizeof(*comps));
                if (!grown) {
                    free(comps);
                    free(copy);
                    return KEEL_IO_OTHER;
                }
                comps = grown;
                comp_cap = next_cap;
            }
            comps[count++] = copy + written;
            memcpy(copy + written, pv.ptr + start, seg_len);
            written += seg_len;
            copy[written++] = '\0';
        }
        start = end + 1;
    }

    if (count == 0) {
        free(comps);
        free(copy);
        if (!allow_root_dot) return KEEL_IO_INVALID_PATH;
        if (!osfs_path_beneath(root, root->handle)) return KEEL_IO_PERMISSION_DENIED;
        *out_parent = root->handle;
        *out_parent_owned = false;
        *out_leaf = NULL;
        return KEEL_IO_OK;
    }

    int64_t parent = root->handle;
    bool owned = false;
    for (size_t i = 0; i + 1 < count; ++i) {
        if (!osfs_path_beneath(root, parent)) {
            if (owned) osfs_close_fd(parent);
            free(comps);
            free(copy);
            return KEEL_IO_PERMISSION_DENIED;
        }
        int64_t child = keel_pal_fs_open_child(parent, comps[i], PAL_FS_DIR);
        if (child < 0) {
            if (owned) osfs_close_fd(parent);
            free(comps);
            free(copy);
            return (keel_io_err_t)(-child);
        }
        keel_pal_fs_info info;
        int st = keel_pal_fs_stat(child, NULL, &info);
        if (st != KEEL_IO_OK || info.kind != 2 || info.device != root->device ||
            !osfs_path_beneath(root, child)) {
            osfs_close_fd(child);
            if (owned) osfs_close_fd(parent);
            free(comps);
            free(copy);
            return st != KEEL_IO_OK ? (keel_io_err_t)st : KEEL_IO_PERMISSION_DENIED;
        }
        if (owned) osfs_close_fd(parent);
        parent = child;
        owned = true;
    }

    if (!osfs_path_beneath(root, parent)) {
        if (owned) osfs_close_fd(parent);
        free(comps);
        free(copy);
        return KEEL_IO_PERMISSION_DENIED;
    }

    *out_parent = parent;
    *out_parent_owned = owned;
    *out_copy = copy;
    *out_leaf = comps[count - 1];
    free(comps);
    return KEEL_IO_OK;
}

typedef struct {
    char* name;
    int kind;
} osfs_remove_item_t;

static keel_io_err_t osfs_remove_tree(const struct keel_osfs_root* root, int64_t dir_fd, int depth) {
    if (depth > 256) return KEEL_IO_LIMIT_EXCEEDED;
    if (!osfs_path_beneath(root, dir_fd)) return KEEL_IO_PERMISSION_DENIED;

    uintptr_t cursor = keel_pal_fs_scan_borrowed(dir_fd);
    if (!cursor) return KEEL_IO_OTHER;

    osfs_remove_item_t* items = NULL;
    size_t count = 0;
    size_t cap = 0;
    keel_io_err_t status = KEEL_IO_OK;

    for (;;) {
        int kind = 0;
        const char* name = keel_pal_fs_scan_next(cursor, &kind);
        if (!name) {
            if (kind < 0) status = (keel_io_err_t)(-kind);
            break;
        }
        if (name[0] == '.' && (name[1] == '\0' || (name[1] == '.' && name[2] == '\0'))) {
            continue;
        }
        if (count == cap) {
            size_t next_cap = cap ? cap * 2 : 16;
            osfs_remove_item_t* grown = realloc(items, next_cap * sizeof(*items));
            if (!grown) {
                status = KEEL_IO_OTHER;
                break;
            }
            items = grown;
            cap = next_cap;
        }
        size_t nlen = strlen(name) + 1;
        char* dup = malloc(nlen);
        if (!dup) {
            status = KEEL_IO_OTHER;
            break;
        }
        memcpy(dup, name, nlen);
        items[count].name = dup;
        items[count].kind = kind;
        ++count;
    }
    keel_pal_fs_scan_close(cursor);

    for (size_t i = 0; status == KEEL_IO_OK && i < count; ++i) {
        const char* name = items[i].name;
        keel_pal_fs_info info;
        int st = keel_pal_fs_stat(dir_fd, name, &info);
        if (st == KEEL_IO_NOT_FOUND) continue;
        if (st != KEEL_IO_OK) {
            status = (keel_io_err_t)st;
            break;
        }
        if (info.kind == 2) {
            if (info.device != root->device) {
                status = KEEL_IO_PERMISSION_DENIED;
                break;
            }
            int64_t child_fd = keel_pal_fs_open_child(dir_fd, name, PAL_FS_DIR | PAL_FS_READ);
            if (child_fd < 0) {
                status = (keel_io_err_t)(-child_fd);
                break;
            }
            keel_pal_fs_info cinfo;
            int cst = keel_pal_fs_stat(child_fd, NULL, &cinfo);
            if (cst != KEEL_IO_OK || cinfo.kind != 2 || cinfo.device != root->device ||
                !osfs_path_beneath(root, child_fd)) {
                osfs_close_fd(child_fd);
                status = cst != KEEL_IO_OK ? (keel_io_err_t)cst : KEEL_IO_PERMISSION_DENIED;
                break;
            }
            status = osfs_remove_tree(root, child_fd, depth + 1);
            osfs_close_fd(child_fd);
            if (status != KEEL_IO_OK) break;
            if (!osfs_path_beneath(root, dir_fd)) {
                status = KEEL_IO_PERMISSION_DENIED;
                break;
            }
            status = (keel_io_err_t)osfs_unlink_at(dir_fd, name, true);
        } else {
            /* Never follow symlinks: unlinking a symlink removes only the link entry. */
            if (info.kind != 3 && info.device != root->device) {
                status = KEEL_IO_PERMISSION_DENIED;
                break;
            }
            if (!osfs_path_beneath(root, dir_fd)) {
                status = KEEL_IO_PERMISSION_DENIED;
                break;
            }
            status = (keel_io_err_t)osfs_unlink_at(dir_fd, name, false);
        }
    }

    for (size_t i = 0; i < count; ++i) free(items[i].name);
    free(items);
    return status;
}

int64_t kova_rt_fs_os_remove_all(int64_t fs, const char* path) {
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!fs) return KEEL_IO_CLOSED;
    if (!path) return KEEL_IO_INVALID_PATH;

    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    if (!handle || !handle->root) {
        keel_osfs_release_handle(handle);
        return KEEL_IO_CLOSED;
    }

    int64_t parent = -1;
    bool parent_owned = false;
    char* copy = NULL;
    const char* leaf = NULL;
    keel_io_err_t status = osfs_walk_parent(handle->root, path, false,
                                            &parent, &parent_owned, &copy, &leaf);
    if (status == KEEL_IO_OK) {
        keel_pal_fs_info info;
        int st = keel_pal_fs_stat(parent, leaf, &info);
        if (st != KEEL_IO_OK) {
            status = (keel_io_err_t)st;
        } else if (info.kind == 2) {
            if (info.device != handle->root->device) {
                status = KEEL_IO_PERMISSION_DENIED;
            } else {
                int64_t dir_fd = keel_pal_fs_open_child(parent, leaf, PAL_FS_DIR | PAL_FS_READ);
                if (dir_fd < 0) {
                    status = (keel_io_err_t)(-dir_fd);
                } else {
                    keel_pal_fs_info dinfo;
                    int dst = keel_pal_fs_stat(dir_fd, NULL, &dinfo);
                    if (dst != KEEL_IO_OK || dinfo.kind != 2 || dinfo.device != handle->root->device ||
                        !osfs_path_beneath(handle->root, dir_fd)) {
                        status = dst != KEEL_IO_OK ? (keel_io_err_t)dst : KEEL_IO_PERMISSION_DENIED;
                    } else {
                        status = osfs_remove_tree(handle->root, dir_fd, 0);
                    }
                    osfs_close_fd(dir_fd);
                    if (status == KEEL_IO_OK) {
                        if (!osfs_path_beneath(handle->root, parent)) {
                            status = KEEL_IO_PERMISSION_DENIED;
                        } else {
                            status = (keel_io_err_t)osfs_unlink_at(parent, leaf, true);
                        }
                    }
                }
            }
        } else {
            if (info.kind != 3 && info.device != handle->root->device) {
                status = KEEL_IO_PERMISSION_DENIED;
            } else if (!osfs_path_beneath(handle->root, parent)) {
                status = KEEL_IO_PERMISSION_DENIED;
            } else {
                status = (keel_io_err_t)osfs_unlink_at(parent, leaf, false);
            }
        }
    }

    if (parent_owned) osfs_close_fd(parent);
    free(copy);
    keel_osfs_release_handle(handle);
    return status;
}

int64_t kova_rt_fs_os_chmod(int64_t fs, const char* path, uint32_t mode) {
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!fs) return KEEL_IO_CLOSED;
    if (!path) return KEEL_IO_INVALID_PATH;

    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    if (!handle || !handle->root) {
        keel_osfs_release_handle(handle);
        return KEEL_IO_CLOSED;
    }

    int64_t parent = -1;
    bool parent_owned = false;
    char* copy = NULL;
    const char* leaf = NULL;
    keel_io_err_t status = osfs_walk_parent(handle->root, path, false,
                                            &parent, &parent_owned, &copy, &leaf);
    if (status == KEEL_IO_OK) {
        keel_pal_fs_info info;
        int st = keel_pal_fs_stat(parent, leaf, &info);
        if (st != KEEL_IO_OK) {
            status = (keel_io_err_t)st;
        } else if (info.kind == 3 || info.device != handle->root->device) {
            status = KEEL_IO_PERMISSION_DENIED;
        } else {
#if defined(_WIN32)
            int64_t fd = keel_pal_fs_open_child(parent, leaf, PAL_FS_TOUCH);
            if (fd < 0) {
                status = (keel_io_err_t)(-fd);
            } else {
                status = (keel_io_err_t)keel_pal_fs_chmod(fd, (int)(mode & 07777u));
                osfs_close_fd(fd);
            }
#elif defined(__APPLE__)
            int rc;
            do {
                rc = fchmodat((int)parent, leaf, (mode_t)(mode & 07777u), AT_SYMLINK_NOFOLLOW);
            } while (rc != 0 && errno == EINTR);
            status = rc == 0 ? KEEL_IO_OK : (keel_io_err_t)keel_pal_fs_errno();
#else
            int fd;
            do {
                fd = openat((int)parent, leaf, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
            } while (fd < 0 && errno == EINTR);
            if (fd >= 0) {
                keel_pal_fs_info finfo;
                int fst = keel_pal_fs_stat(fd, NULL, &finfo);
                if (fst != KEEL_IO_OK || finfo.kind == 3 || finfo.device != handle->root->device) {
                    status = fst != KEEL_IO_OK ? (keel_io_err_t)fst : KEEL_IO_PERMISSION_DENIED;
                } else {
                    int rc;
                    do {
                        rc = fchmod(fd, (mode_t)(mode & 07777u));
                    } while (rc != 0 && errno == EINTR);
                    status = rc == 0 ? KEEL_IO_OK : (keel_io_err_t)keel_pal_fs_errno();
                }
                close(fd);
            } else if (errno == EACCES) {
                /* File may currently have 0000 permissions; re-verify stat and use fchmodat. */
                keel_pal_fs_info rinfo;
                int rst = keel_pal_fs_stat(parent, leaf, &rinfo);
                if (rst != KEEL_IO_OK || rinfo.kind == 3 || rinfo.device != handle->root->device) {
                    status = rst != KEEL_IO_OK ? (keel_io_err_t)rst : KEEL_IO_PERMISSION_DENIED;
                } else {
                    int rc;
                    do {
                        rc = fchmodat((int)parent, leaf, (mode_t)(mode & 07777u), 0);
                    } while (rc != 0 && errno == EINTR);
                    status = rc == 0 ? KEEL_IO_OK : (keel_io_err_t)keel_pal_fs_errno();
                }
            } else {
                status = (keel_io_err_t)keel_pal_fs_errno();
            }
#endif
        }
    }

    if (parent_owned) osfs_close_fd(parent);
    free(copy);
    keel_osfs_release_handle(handle);
    return status;
}

int64_t kova_rt_fs_os_mtime_ns(int64_t fs, const char* path, int64_t* out_ns) {
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
    if (!fs) return KEEL_IO_CLOSED;
    if (!path || !out_ns) return KEEL_IO_INVALID_PATH;

    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    if (!handle || !handle->root) {
        keel_osfs_release_handle(handle);
        return KEEL_IO_CLOSED;
    }

    int64_t parent = -1;
    bool parent_owned = false;
    char* copy = NULL;
    const char* leaf = NULL;
    keel_io_err_t status = osfs_walk_parent(handle->root, path, true,
                                            &parent, &parent_owned, &copy, &leaf);
    if (status == KEEL_IO_OK) {
        keel_pal_fs_info info;
        int st = keel_pal_fs_stat(parent, leaf, &info);
        if (st != KEEL_IO_OK) {
            status = (keel_io_err_t)st;
        } else if (info.kind == 3 || info.device != handle->root->device) {
            status = KEEL_IO_PERMISSION_DENIED;
        } else {
            *out_ns = info.mtime_ns;
        }
    }

    if (parent_owned) osfs_close_fd(parent);
    free(copy);
    keel_osfs_release_handle(handle);
    return status;
}
