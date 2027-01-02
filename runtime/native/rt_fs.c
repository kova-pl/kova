#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_fs.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_types.h"
#include "kova_pal_fs.h"

#include <stdio.h>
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

int64_t keel_fs_os_write_bytes_atomic_nofsync(int64_t fs, const char* path, int64_t bytes_handle) {
    if (!fs) return KEEL_IO_CLOSED;
    if (!path) return KEEL_IO_INVALID_PATH;
    if (!bytes_handle) return KEEL_IO_OTHER;
    const uint8_t* data = (const uint8_t*)keel_bytes_data(bytes_handle);
    int64_t len = keel_bytes_len(bytes_handle);
    if (len < 0 || (!data && len > 0)) return KEEL_IO_OTHER;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_path_view_t name = cstr_path(path);
    keel_io_err_t result = keel_osfs_write_atomic_nofsync(handle, name.ptr, name.len, data, (size_t)len);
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

static int osfs_info_at(int64_t fd, const char* name, keel_pal_fs_info* out) {
    keel_pal_fs_info info = keel_pal_fs_info_at(fd, name);
    if (info.kind < 0) return -info.kind;
    *out = info;
    return KEEL_IO_OK;
}

#if defined(__linux__)
static keel_io_err_t osfs_resolve_dir_componentwise(const struct keel_osfs_root* root,
                                                    const char* rel_dir,
                                                    keel_pal_fs_info* out) {
    if (!root || !rel_dir || !*rel_dir) return KEEL_IO_INVALID_PATH;

    char* path = strdup(rel_dir);
    if (!path) return KEEL_IO_OTHER;
    int64_t parent = root->handle;
    int64_t child = -1;
    char* component = path;
    keel_io_err_t status = KEEL_IO_OK;
    keel_pal_fs_info current;
    for (;;) {
        char* slash = strchr(component, '/');
        if (slash) *slash = '\0';
        child = keel_pal_fs_open_child(parent, component, PAL_FS_DIR);
        if (child < 0) {
            status = (keel_io_err_t)(-child);
            break;
        }
        status = osfs_info_at(child, NULL, &current);
        if (status != KEEL_IO_OK || current.kind != 2 || current.device != root->device) {
            if (status == KEEL_IO_OK) status = KEEL_IO_PERMISSION_DENIED;
            osfs_close_fd(child);
            child = -1;
            break;
        }
        if (parent != root->handle) osfs_close_fd(parent);
        parent = child;
        child = -1;
        if (!slash) {
            *out = current;
            break;
        }
        component = slash + 1;
    }
    if (parent != root->handle) osfs_close_fd(parent);
    if (child >= 0) osfs_close_fd(child);
    free(path);
    return status;
}
#endif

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

/* Verify that dir_fd still refers to the confined directory at rel_dir beneath
 * root. On Linux this re-resolves rel_dir from root->handle via openat2
 * (RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV) and verifies device,
 * inode, and directory kind; only -PAL_FS_UNSUPPORTED triggers the non-openat2
 * fallback. Any other resolution error is treated as a confinement failure.
 *
 * Residual limitation: POSIX has no atomic unlinkat2/RESOLVE_BENEATH syscall,
 * and kernels without openat2 cannot atomically prevent concurrent parent
 * directory renames across separate syscalls; this check narrows the window and
 * catches post-rename identity drift before mutating or traversing. */
static keel_io_err_t osfs_verify_dir_beneath(const struct keel_osfs_root* root,
                                             int64_t dir_fd, const char* rel_dir) {
    if (!root) return KEEL_IO_CLOSED;
#if defined(__APPLE__)
    (void)rel_dir;
    return osfs_path_beneath(root, dir_fd) ? KEEL_IO_OK : KEEL_IO_PERMISSION_DENIED;
#elif defined(__linux__)
    if (dir_fd == root->handle) return KEEL_IO_OK;
    if (!rel_dir || !*rel_dir) return KEEL_IO_PERMISSION_DENIED;

    int64_t resolved = keel_pal_fs_open_beneath(root->handle, rel_dir, PAL_FS_DIR | PAL_FS_READ);
    if (resolved == -(int64_t)PAL_FS_UNSUPPORTED) {
        keel_pal_fs_info live;
        keel_pal_fs_info expected;
        int lst = osfs_info_at(dir_fd, NULL, &live);
        int est = osfs_resolve_dir_componentwise(root, rel_dir, &expected);
        if (lst != KEEL_IO_OK) return (keel_io_err_t)lst;
        if (est != KEEL_IO_OK) return (keel_io_err_t)est;
        if (live.kind != 2 || expected.kind != 2 ||
            live.device != root->device || expected.device != root->device ||
            live.device != expected.device || live.inode != expected.inode) {
            return KEEL_IO_PERMISSION_DENIED;
        }
        return KEEL_IO_OK;
    }
    if (resolved < 0) return KEEL_IO_PERMISSION_DENIED;

    keel_pal_fs_info live;
    keel_pal_fs_info expected;
    int lst = osfs_info_at(dir_fd, NULL, &live);
    int est = osfs_info_at(resolved, NULL, &expected);
    osfs_close_fd(resolved);
    if (lst != KEEL_IO_OK) return (keel_io_err_t)lst;
    if (est != KEEL_IO_OK) return (keel_io_err_t)est;
    if (live.kind != 2 || expected.kind != 2 ||
        live.device != root->device || expected.device != root->device ||
        live.device != expected.device || live.inode != expected.inode) {
        return KEEL_IO_PERMISSION_DENIED;
    }
    return KEEL_IO_OK;
#else
    (void)dir_fd;
    (void)rel_dir;
    return KEEL_IO_OK;
#endif
}

/* Open a child directory confined beneath root and verify its directory kind,
 * root device, and (when expected_info is non-NULL) device/inode identity.
 * On Linux, prefers keel_pal_fs_open_beneath and falls back to open_child ONLY
 * when the kernel reports -PAL_FS_UNSUPPORTED. */
static keel_io_err_t osfs_open_dir_confined(const struct keel_osfs_root* root,
                                            int64_t parent_fd, const char* full_rel,
                                            const char* name,
                                            const keel_pal_fs_info* expected_info,
                                            int64_t* out_fd) {
    *out_fd = -1;
    if (!root) return KEEL_IO_CLOSED;

    int64_t fd;
#if defined(__linux__)
    if (!full_rel || !*full_rel) return KEEL_IO_INVALID_PATH;
    fd = keel_pal_fs_open_beneath(root->handle, full_rel, PAL_FS_DIR | PAL_FS_READ);
    if (fd == -(int64_t)PAL_FS_UNSUPPORTED) {
        fd = keel_pal_fs_open_child(parent_fd, name, PAL_FS_DIR | PAL_FS_READ);
    }
#else
    (void)full_rel;
    fd = keel_pal_fs_open_child(parent_fd, name, PAL_FS_DIR | PAL_FS_READ);
#endif
    if (fd < 0) return (keel_io_err_t)(-fd);

    keel_pal_fs_info dinfo;
    int dst = osfs_info_at(fd, NULL, &dinfo);
    if (dst != KEEL_IO_OK || dinfo.kind != 2 || dinfo.device != root->device ||
        (expected_info && (dinfo.device != expected_info->device || dinfo.inode != expected_info->inode)) ||
        !osfs_path_beneath(root, fd)) {
        osfs_close_fd(fd);
        return dst != KEEL_IO_OK ? (keel_io_err_t)dst : KEEL_IO_PERMISSION_DENIED;
    }

    *out_fd = fd;
    return KEEL_IO_OK;
}

static char* osfs_join_rel(const char* dir_rel, const char* name) {
    size_t dlen = dir_rel ? strlen(dir_rel) : 0;
    size_t nlen = strlen(name);
    size_t need = (dlen ? dlen + 1 : 0) + nlen + 1;
    char* out = malloc(need);
    if (!out) return NULL;
    if (dlen) {
        memcpy(out, dir_rel, dlen);
        out[dlen] = '/';
        memcpy(out + dlen + 1, name, nlen + 1);
    } else {
        memcpy(out, name, nlen + 1);
    }
    return out;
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

typedef struct {
    int64_t parent;
    bool parent_owned;
    char* full_rel;
    char* parent_rel;
    const char* leaf;
} osfs_walk_t;

static void osfs_walk_cleanup(osfs_walk_t* walk) {
    if (!walk) return;
    if (walk->parent_owned) osfs_close_fd(walk->parent);
    free(walk->parent_rel);
    free(walk->full_rel);
    *walk = (osfs_walk_t){.parent = -1};
}

/* Walk a validated relative path beneath root and return the confined parent
 * directory descriptor, normalized relative paths, and leaf component. When
 * allow_root_dot is true and path normalizes to ".", out->leaf is set to NULL
 * and out->parent to root->handle.
 *
 * On Linux, multi-component parent directories are resolved directly via
 * keel_pal_fs_open_beneath; component-by-component traversal is used ONLY when
 * the kernel reports -PAL_FS_UNSUPPORTED (never on permission or resolution
 * errors). */
static keel_io_err_t osfs_walk_parent(const struct keel_osfs_root* root, const char* path,
                                      bool allow_root_dot, osfs_walk_t* out) {
    *out = (osfs_walk_t){.parent = -1};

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
        keel_io_err_t rv = osfs_verify_dir_beneath(root, root->handle, NULL);
        if (rv != KEEL_IO_OK) return rv;
        out->parent = root->handle;
        out->parent_owned = false;
        out->leaf = NULL;
        return KEEL_IO_OK;
    }

    /* Build slash-separated normalized full_rel (and parent_rel when nested). */
    char* full_rel = malloc(written);
    if (!full_rel) {
        free(comps);
        free(copy);
        return KEEL_IO_OTHER;
    }
    size_t fpos = 0;
    size_t leaf_offset = 0;
    for (size_t i = 0; i < count; ++i) {
        if (i > 0) full_rel[fpos++] = '/';
        if (i + 1 == count) leaf_offset = fpos;
        size_t clen = strlen(comps[i]);
        memcpy(full_rel + fpos, comps[i], clen);
        fpos += clen;
    }
    full_rel[fpos] = '\0';

    char* parent_rel = NULL;
    if (count > 1) {
        size_t plen = leaf_offset - 1;
        parent_rel = malloc(plen + 1);
        if (!parent_rel) {
            free(full_rel);
            free(comps);
            free(copy);
            return KEEL_IO_OTHER;
        }
        memcpy(parent_rel, full_rel, plen);
        parent_rel[plen] = '\0';
    }

    int64_t parent = root->handle;
    bool owned = false;
    bool resolved_parent = false;

#if defined(__linux__)
    if (count > 1) {
        int64_t pfd = keel_pal_fs_open_beneath(root->handle, parent_rel, PAL_FS_DIR | PAL_FS_READ);
        if (pfd >= 0) {
            keel_pal_fs_info pinfo;
            int pst = osfs_info_at(pfd, NULL, &pinfo);
            if (pst != KEEL_IO_OK || pinfo.kind != 2 || pinfo.device != root->device) {
                osfs_close_fd(pfd);
                free(parent_rel);
                free(full_rel);
                free(comps);
                free(copy);
                return pst != KEEL_IO_OK ? (keel_io_err_t)pst : KEEL_IO_PERMISSION_DENIED;
            }
            parent = pfd;
            owned = true;
            resolved_parent = true;
        } else if (pfd != -(int64_t)PAL_FS_UNSUPPORTED) {
            /* Do not fall back on permission denied or general resolution errors. */
            free(parent_rel);
            free(full_rel);
            free(comps);
            free(copy);
            return (keel_io_err_t)(-pfd);
        }
    }
#endif

    if (!resolved_parent) {
        for (size_t i = 0; i + 1 < count; ++i) {
            if (!osfs_path_beneath(root, parent)) {
                if (owned) osfs_close_fd(parent);
                free(parent_rel);
                free(full_rel);
                free(comps);
                free(copy);
                return KEEL_IO_PERMISSION_DENIED;
            }
            keel_pal_fs_info einfo;
            int est = osfs_info_at(parent, comps[i], &einfo);
            if (est != KEEL_IO_OK || einfo.kind != 2 || einfo.device != root->device) {
                if (owned) osfs_close_fd(parent);
                free(parent_rel);
                free(full_rel);
                free(comps);
                free(copy);
                return est != KEEL_IO_OK ? (keel_io_err_t)est : KEEL_IO_PERMISSION_DENIED;
            }
            int64_t child = keel_pal_fs_open_child(parent, comps[i], PAL_FS_DIR | PAL_FS_READ);
            if (child < 0) {
                if (owned) osfs_close_fd(parent);
                free(parent_rel);
                free(full_rel);
                free(comps);
                free(copy);
                return (keel_io_err_t)(-child);
            }
            keel_pal_fs_info info;
            int st = osfs_info_at(child, NULL, &info);
            if (st != KEEL_IO_OK || info.kind != 2 || info.device != root->device ||
                info.device != einfo.device || info.inode != einfo.inode ||
                !osfs_path_beneath(root, child)) {
                osfs_close_fd(child);
                if (owned) osfs_close_fd(parent);
                free(parent_rel);
                free(full_rel);
                free(comps);
                free(copy);
                return st != KEEL_IO_OK ? (keel_io_err_t)st : KEEL_IO_PERMISSION_DENIED;
            }
            if (owned) osfs_close_fd(parent);
            parent = child;
            owned = true;
        }
    }

    if (!osfs_path_beneath(root, parent)) {
        if (owned) osfs_close_fd(parent);
        free(parent_rel);
        free(full_rel);
        free(comps);
        free(copy);
        return KEEL_IO_PERMISSION_DENIED;
    }

    out->parent = parent;
    out->parent_owned = owned;
    out->full_rel = full_rel;
    out->parent_rel = parent_rel;
    out->leaf = full_rel + leaf_offset;
    free(comps);
    free(copy);
    return KEEL_IO_OK;
}

typedef struct {
    char* name;
    int kind;
} osfs_remove_item_t;

static keel_io_err_t osfs_remove_tree(const struct keel_osfs_root* root, int64_t dir_fd,
                                      const char* rel_dir, int depth) {
    if (depth > 256) return KEEL_IO_LIMIT_EXCEEDED;
    keel_io_err_t verify = osfs_verify_dir_beneath(root, dir_fd, rel_dir);
    if (verify != KEEL_IO_OK) return verify;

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
        int st = osfs_info_at(dir_fd, name, &info);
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
            char* child_rel = osfs_join_rel(rel_dir, name);
            if (!child_rel) {
                status = KEEL_IO_OTHER;
                break;
            }
            int64_t child_fd = -1;
            status = osfs_open_dir_confined(root, dir_fd, child_rel, name, &info, &child_fd);
            if (status == KEEL_IO_OK) {
                status = osfs_remove_tree(root, child_fd, child_rel, depth + 1);
                osfs_close_fd(child_fd);
            }
            free(child_rel);
            if (status != KEEL_IO_OK) break;
            status = osfs_verify_dir_beneath(root, dir_fd, rel_dir);
            if (status != KEEL_IO_OK) break;
            status = (keel_io_err_t)osfs_unlink_at(dir_fd, name, true);
        } else {
            /* Never follow symlinks: unlinking a symlink removes only the link entry. */
            if (info.kind != 3 && info.device != root->device) {
                status = KEEL_IO_PERMISSION_DENIED;
                break;
            }
            status = osfs_verify_dir_beneath(root, dir_fd, rel_dir);
            if (status != KEEL_IO_OK) break;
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

    osfs_walk_t walk = {.parent = -1};
    keel_io_err_t status = osfs_walk_parent(handle->root, path, false, &walk);
    if (status == KEEL_IO_OK) {
        keel_pal_fs_info info;
        int st = osfs_info_at(walk.parent, walk.leaf, &info);
        if (st != KEEL_IO_OK) {
            status = (keel_io_err_t)st;
        } else if (info.kind == 2) {
            if (info.device != handle->root->device) {
                status = KEEL_IO_PERMISSION_DENIED;
            } else {
                int64_t dir_fd = -1;
                status = osfs_open_dir_confined(handle->root, walk.parent, walk.full_rel,
                                                walk.leaf, &info, &dir_fd);
                if (status == KEEL_IO_OK) {
                    status = osfs_remove_tree(handle->root, dir_fd, walk.full_rel, 0);
                    osfs_close_fd(dir_fd);
                    if (status == KEEL_IO_OK) {
                        status = osfs_verify_dir_beneath(handle->root, walk.parent, walk.parent_rel);
                        if (status == KEEL_IO_OK) {
                            status = (keel_io_err_t)osfs_unlink_at(walk.parent, walk.leaf, true);
                        }
                    }
                }
            }
        } else {
            if (info.kind != 3 && info.device != handle->root->device) {
                status = KEEL_IO_PERMISSION_DENIED;
            } else {
                status = osfs_verify_dir_beneath(handle->root, walk.parent, walk.parent_rel);
                if (status == KEEL_IO_OK) {
                    status = (keel_io_err_t)osfs_unlink_at(walk.parent, walk.leaf, false);
                }
            }
        }
    }

    osfs_walk_cleanup(&walk);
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

    osfs_walk_t walk = {.parent = -1};
    keel_io_err_t status = osfs_walk_parent(handle->root, path, false, &walk);
    if (status == KEEL_IO_OK) {
        status = osfs_verify_dir_beneath(handle->root, walk.parent, walk.parent_rel);
    }
    if (status == KEEL_IO_OK) {
        keel_pal_fs_info info;
        int st = osfs_info_at(walk.parent, walk.leaf, &info);
        if (st != KEEL_IO_OK) {
            status = (keel_io_err_t)st;
        } else if ((info.kind != 1 && info.kind != 2) || info.device != handle->root->device) {
            status = KEEL_IO_PERMISSION_DENIED;
        } else {
#if defined(_WIN32)
            int64_t fd = keel_pal_fs_open_child(walk.parent, walk.leaf, PAL_FS_TOUCH);
            if (fd < 0) {
                status = (keel_io_err_t)(-fd);
            } else {
                status = (keel_io_err_t)keel_pal_fs_chmod(fd, (int)(mode & 07777u));
                osfs_close_fd(fd);
            }
#else
            int open_flags = O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK | O_NOCTTY;
            if (info.kind == 2) open_flags |= O_DIRECTORY;
            int fd;
            do {
                fd = openat((int)walk.parent, walk.leaf, open_flags);
            } while (fd < 0 && errno == EINTR);
            if (fd >= 0) {
                keel_pal_fs_info finfo;
                int fst = osfs_info_at(fd, NULL, &finfo);
                if (fst != KEEL_IO_OK || (finfo.kind != 1 && finfo.kind != 2) ||
                    finfo.kind != info.kind ||
                    (finfo.mode & S_IFMT) != (info.mode & S_IFMT) ||
                    finfo.device != handle->root->device || finfo.device != info.device ||
                    finfo.inode != info.inode) {
                    status = fst != KEEL_IO_OK ? (keel_io_err_t)fst : KEEL_IO_PERMISSION_DENIED;
                } else {
                    status = osfs_verify_dir_beneath(handle->root, walk.parent, walk.parent_rel);
                    if (status == KEEL_IO_OK) {
                        int rc;
                        do {
                            rc = fchmod(fd, (mode_t)(mode & 07777u));
                        } while (rc != 0 && errno == EINTR);
                        status = rc == 0 ? KEEL_IO_OK : (keel_io_err_t)keel_pal_fs_errno();
                    }
                }
                close(fd);
            } else if (errno == EACCES) {
#if defined(__linux__) && defined(O_PATH)
                /* The entry may be an owned 0000 file or directory that cannot
                 * be opened with O_RDONLY. Bind to the exact object using
                 * O_PATH | O_NOFOLLOW, verify its type/device/inode, and chmod
                 * through /proc/self/fd/<pfd> instead of falling back to
                 * symlink-following fchmodat(..., 0).
                 *
                 * Residual limitation: if /proc/self/fd is unavailable or
                 * restricted, chmod cannot safely mutate an unreadable fd and
                 * returns an explicit error instead of using a path fallback. */
                int pfd;
                do {
                    pfd = openat((int)walk.parent, walk.leaf, O_PATH | O_NOFOLLOW | O_CLOEXEC);
                } while (pfd < 0 && errno == EINTR);
                if (pfd < 0) {
                    status = (keel_io_err_t)keel_pal_fs_errno();
                } else {
                    keel_pal_fs_info pinfo;
                    int pst = osfs_info_at(pfd, NULL, &pinfo);
                    if (pst != KEEL_IO_OK || (pinfo.kind != 1 && pinfo.kind != 2) ||
                        pinfo.kind != info.kind ||
                        (pinfo.mode & S_IFMT) != (info.mode & S_IFMT) ||
                        pinfo.device != handle->root->device || pinfo.device != info.device ||
                        pinfo.inode != info.inode) {
                        status = pst != KEEL_IO_OK ? (keel_io_err_t)pst : KEEL_IO_PERMISSION_DENIED;
                    } else {
                        status = osfs_verify_dir_beneath(handle->root, walk.parent, walk.parent_rel);
                        if (status == KEEL_IO_OK) {
                            char proc_fd[64];
                            int plen = snprintf(proc_fd, sizeof(proc_fd), "/proc/self/fd/%d", pfd);
                            if (plen <= 0 || (size_t)plen >= sizeof(proc_fd)) {
                                status = KEEL_IO_OTHER;
                            } else {
                                int rc;
                                do {
                                    rc = chmod(proc_fd, (mode_t)(mode & 07777u));
                                } while (rc != 0 && errno == EINTR);
                                if (rc == 0) {
                                    status = KEEL_IO_OK;
                                } else if (errno == ENOENT || errno == ENOTDIR) {
                                    /* /proc/self/fd unavailable: avoid reporting missing target. */
                                    status = KEEL_IO_OTHER;
                                } else {
                                    status = (keel_io_err_t)keel_pal_fs_errno();
                                }
                            }
                        }
                    }
                    close(pfd);
                }
#else
                /* Without O_PATH (including macOS), an unreadable entry cannot
                 * be safely bound to a verified fd; return an explicit error
                 * rather than falling back to path-based fchmodat(). */
                status = KEEL_IO_PERMISSION_DENIED;
#endif
            } else {
                status = (keel_io_err_t)keel_pal_fs_errno();
            }
#endif
        }
    }

    osfs_walk_cleanup(&walk);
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

    osfs_walk_t walk = {.parent = -1};
    keel_io_err_t status = osfs_walk_parent(handle->root, path, true, &walk);
    if (status == KEEL_IO_OK) {
        status = osfs_verify_dir_beneath(handle->root, walk.parent, walk.parent_rel);
    }
    if (status == KEEL_IO_OK) {
        keel_pal_fs_info info;
        int st = osfs_info_at(walk.parent, walk.leaf, &info);
        if (st != KEEL_IO_OK) {
            status = (keel_io_err_t)st;
        } else if (info.kind == 3 || info.device != handle->root->device) {
            status = KEEL_IO_PERMISSION_DENIED;
        } else {
            *out_ns = info.mtime_ns;
        }
    }

    osfs_walk_cleanup(&walk);
    keel_osfs_release_handle(handle);
    return status;
}
