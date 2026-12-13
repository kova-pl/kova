#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"

#include <stdlib.h>
#include <string.h>

/* Native string adapters for capability-scoped OS filesystems. */
static KEEL_THREAD_LOCAL keel_io_err_t fs_os_error;

static const char* fs_error(keel_io_err_t error) {
    fs_os_error = error;
    return "";
}

int64_t keel_fs_os_open(const char* root) {
    return keel_osfs_open_handle(root, &fs_os_error);
}

const char* keel_fs_os_temp_dir(int64_t fs) {
    const size_t capacity = 64;
    char* name = keel_rt_alloc_cstr(capacity - 1);
    if (!name) return fs_error(KEEL_IO_OTHER);
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    fs_os_error = keel_osfs_temp_dir(handle, name, capacity);
    keel_osfs_release_handle(handle);
    if (fs_os_error == KEEL_IO_OK) return name;
    if (!keel_mem_has_scoped_arena()) free(name);
    return "";
}

static const char* osfs_read_string(keel_osfs_t* fs, const char* path, size_t limit) {
    keel_fs_t view = keel_osfs_as_fs(fs);
    keel_path_view_t name = {path, path ? strlen(path) : 0};
    size_t capacity;
    fs_os_error = view.read_bounded(view.ctx, name, NULL, limit, &capacity);
    if (fs_os_error != KEEL_IO_OK) return "";

    /* A file can grow after the size probe. Retry within the caller's bound,
     * keeping each actual read on a single open file. */
    for (;;) {
        char* data = keel_rt_alloc_cstr(capacity);
        if (!data) return fs_error(KEEL_IO_OTHER);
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
    if (!fs) return fs_error(KEEL_IO_CLOSED);
    if (max_bytes < 0 || (uint64_t)max_bytes >= SIZE_MAX) return fs_error(KEEL_IO_LIMIT_EXCEEDED);
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    const char* result = osfs_read_string(handle, path, (size_t)max_bytes);
    keel_osfs_release_handle(handle);
    return result;
}

int64_t keel_fs_os_last_err(void) { return fs_os_error; }

/* Match the backend IDs in rt.fs.c_abi_exports. C owns both sides of
 * the by-value callback ABI, including calls into arbitrary mounted views. */
extern int32_t kova_fs_read(int, void*, const keel_path_view_t*, uint8_t*, size_t, size_t*);
extern int32_t kova_fs_write(int, void*, bool, const keel_path_view_t*, const uint8_t*, size_t);
extern int32_t kova_fs_remove(int, void*, bool, const keel_path_view_t*);
#define FS_VIEW(tag, id, type, ro) \
static keel_io_err_t tag##_read(void* c, keel_path_view_t p, uint8_t* d, size_t n, size_t* out) { \
    return kova_fs_read(id, c, &p, d, n, out); \
} \
static keel_io_err_t tag##_write(void* c, bool r, keel_path_view_t p, const uint8_t* d, size_t n) { \
    return kova_fs_write(id, c, r, &p, d, n); \
} \
static keel_io_err_t tag##_remove(void* c, bool r, keel_path_view_t p) { \
    return kova_fs_remove(id, c, r, &p); \
} \
keel_fs_t keel_##tag##_as_fs(type* ctx) { \
    return (keel_fs_t){(void*)ctx, ro, tag##_read, tag##_write, tag##_remove}; \
}
FS_VIEW(osfs, 0, keel_osfs_t, false)
FS_VIEW(memfs, 1, keel_memfs_t, false)
FS_VIEW(embedfs, 2, const keel_embedfs_t, true)
FS_VIEW(simfs, 3, keel_simfs_t, false)
FS_VIEW(mountfs, 4, keel_mountfs_t, false)
keel_fs_t keel_fs_read_only(keel_fs_t fs) {
    return (keel_fs_t){fs.ctx, true, fs.read_bounded, embedfs_write, embedfs_remove};
}
int32_t kova_fs_call_read(const keel_fs_t* f, const char* p, size_t len, uint8_t* d, size_t n, size_t* out) {
    return f->read_bounded(f->ctx, (keel_path_view_t){p, len}, d, n, out);
}
int32_t kova_fs_call_write(const keel_fs_t* f, const char* p, size_t len, const uint8_t* d, size_t n) {
    return f->write_atomic(f->ctx, f->read_only, (keel_path_view_t){p, len}, d, n);
}
int32_t kova_fs_call_remove(const keel_fs_t* f, const char* p, size_t len) {
    return f->remove_file(f->ctx, f->read_only, (keel_path_view_t){p, len});
}
