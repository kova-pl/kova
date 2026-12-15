#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_types.h"

#include <stdlib.h>
#include <string.h>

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
