/* Compatibility for the checked-in portable compiler seed. The seed imports
 * the legacy FS and cache ABI before it can compile the native Kova runtime.
 * These entry points belong exclusively to the private bootstrap link. */
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_host_os.h"
#include "keel/runtime/rt_keel_abi.h"

#include <stdio.h>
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

static keel_io_err_t read_unavailable(void *ctx, keel_path_view_t path, uint8_t *out,
                                      size_t capacity, size_t *size) {
    (void)ctx; (void)path; (void)out; (void)capacity;
    if (size) *size = 0;
    return KEEL_IO_CLOSED;
}
static keel_io_err_t write_unavailable(void *ctx, bool ro, keel_path_view_t path,
                                       const uint8_t *data, size_t size) {
    (void)ctx; (void)ro; (void)path; (void)data; (void)size;
    return KEEL_IO_CLOSED;
}
static keel_io_err_t remove_unavailable(void *ctx, bool ro, keel_path_view_t path) {
    (void)ctx; (void)ro; (void)path;
    return KEEL_IO_CLOSED;
}

int64_t keel_osfs_open_handle(const char *root, keel_io_err_t *status) {
    (void)root;
    *status = KEEL_IO_CLOSED;
    return 0;
}
keel_osfs_t *keel_osfs_acquire_handle(int64_t id) { (void)id; return NULL; }
void keel_osfs_release_handle(keel_osfs_t *fs) { (void)fs; }
keel_fs_t keel_osfs_as_fs(keel_osfs_t *fs) {
    return (keel_fs_t){fs, true, read_unavailable, write_unavailable, remove_unavailable};
}
keel_io_err_t keel_osfs_read_at_bytes(int64_t fs, const char *path, size_t path_len,
                                      uint64_t offset, uint8_t *out, size_t size, size_t *count) {
    (void)fs; (void)path; (void)path_len; (void)offset; (void)out; (void)size;
    if (count) *count = 0;
    return KEEL_IO_CLOSED;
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
void keel_fs_os_destroy(int64_t fs) { (void)fs; }
int64_t keel_fs_os_exists(int64_t fs, const char *path) { (void)fs; (void)path; return 0; }
int64_t keel_fs_os_is_dir(int64_t fs, const char *path) { (void)fs; (void)path; return 0; }
int64_t keel_fs_os_is_file(int64_t fs, const char *path) { (void)fs; (void)path; return 0; }
const char *keel_fs_os_read_dir(int64_t fs, const char *path) { (void)fs; (void)path; return ""; }
int64_t keel_fs_os_rename(int64_t fs, const char *from, const char *to) {
    (void)fs; (void)from; (void)to; return KEEL_IO_CLOSED;
}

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
    (void)path; (void)output; return -1;
}
uint8_t *keel_host_sha256(const uint8_t *data, uint32_t length, uint8_t *output) {
#if defined(__APPLE__)
    return CC_SHA256(data, length, output);
#else
    (void)data; (void)length; (void)output; return NULL;
#endif
}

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
    keel_io_err_t result = view.write_atomic(view.ctx, view.read_only, cstr_path(path),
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
    keel_io_err_t result = view.write_atomic(view.ctx, view.read_only, cstr_path(path), data, (size_t)len);
    keel_osfs_release_handle(handle);
    return result;
}

static const char* osfs_read_string(keel_osfs_t* fs, const char* path, size_t limit) {
    keel_fs_t view = keel_osfs_as_fs(fs);
    keel_path_view_t name = cstr_path(path);
    size_t capacity;
    fs_os_error = view.read_bounded(view.ctx, name, NULL, limit, &capacity);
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
        fs_os_error = view.read_bounded(view.ctx, name, (uint8_t*)data, capacity, &length);
        if (fs_os_error == KEEL_IO_OK) {
            /* Keel's native String representation ends at its first NUL. */
            if (memchr(data, '\0', length)) fs_os_error = KEEL_IO_OTHER;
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
