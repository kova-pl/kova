#pragma once

#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_sim.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// UTF-8 first @view PathView (zero-alloc, rejects NUL bytes and `..` traversal escapes)
typedef struct {
    const char* ptr;
    size_t len;
} keel_path_view_t;

keel_io_err_t keel_path_validate(keel_path_view_t pv);
bool keel_path_has_traversal(keel_path_view_t pv);

/* Built-in Fs backends honor the execution's FS_READ and FS_WRITE capability.
 * Operations report KEEL_IO_PERMISSION_DENIED when that capability is absent.
 * Callbacks borrow path_ptr[0..path_len) as scalars. Win64 passes a by-value
 * PathView indirectly, while Kova closure entry points use two words. */
typedef struct keel_fs {
    void* ctx;
    bool read_only;
    keel_io_err_t (*read_bounded)(void* ctx, const char* path_ptr, size_t path_len,
                                  uint8_t* out_buf, size_t max_bytes, size_t* out_len);
    keel_io_err_t (*write_atomic)(void* ctx, bool read_only, const char* path_ptr, size_t path_len,
                                  const uint8_t* data, size_t len);
    keel_io_err_t (*remove_file)(void* ctx, bool read_only, const char* path_ptr, size_t path_len);
} keel_fs_t;

/* Return a narrowed view whose mutation callbacks always reject writes. */
keel_fs_t keel_fs_read_only(keel_fs_t fs);

/* A directory capability. Keep it alive while borrowed Fs views or operations
 * are in use. PathView names use '/' separators and cannot cross symlinks or
 * reparse points. The caller chooses the trusted root at initialization. */
typedef struct keel_osfs_root keel_osfs_root_t;
typedef struct {
    keel_osfs_root_t* root;
} keel_osfs_t;

keel_io_err_t keel_osfs_init(keel_osfs_t* fs, const char* root_path);
void keel_osfs_destroy(keel_osfs_t* fs);
/* Creates the owned ID used by the Keel OsFs ABI. */
int64_t keel_osfs_open_handle(const char* root_path, keel_io_err_t* status);
/* Pins a live ID for a native operation. Release the returned pointer after use. */
keel_osfs_t* keel_osfs_acquire_handle(int64_t id);
void keel_osfs_release_handle(keel_osfs_t* fs);
/* Atomic replacement flushes the new file before publishing its directory
 * entry. Crash persistence of the directory entry is filesystem-dependent. */
keel_fs_t keel_osfs_as_fs(keel_osfs_t* fs);
keel_io_err_t keel_osfs_write_atomic_nofsync(keel_osfs_t* fs, const char* path_ptr, size_t path_len,
                                             const uint8_t* data, size_t len);
/* Positional operations report progress via out_n. Reads can end at EOF;
 * writes create a missing file and can extend it. */
keel_io_err_t keel_osfs_read_at(keel_osfs_t* fs, keel_path_view_t path, uint64_t offset,
                               uint8_t* data, size_t len, size_t* out_n);
/* Scalar ABI taking an owned root ID for Keel callers across native targets. */
keel_io_err_t keel_osfs_read_at_bytes(int64_t fs, const char* path, size_t path_len,
                                    uint64_t offset, uint8_t* data, size_t len, size_t* out_n);
int64_t keel_osfs_open_read_info(int64_t fs, const char* path, size_t path_len,
                                 int64_t max_bytes, uint64_t* size_out);
int64_t keel_osfs_read_fd(int64_t fd, int64_t offset, void* data, size_t size);
void keel_osfs_close_fd(int64_t fd);
keel_io_err_t keel_osfs_write_at(keel_osfs_t* fs, keel_path_view_t path, uint64_t offset,
                                const uint8_t* data, size_t len, size_t* out_n);
keel_io_err_t keel_osfs_mkdir_all(keel_osfs_t* fs, keel_path_view_t path);
/* Remove a regular file or empty directory within the capability. */
keel_io_err_t keel_osfs_remove(keel_osfs_t* fs, keel_path_view_t path);
/* Creates a unique direct child of the root and returns its relative name. */
keel_io_err_t keel_osfs_temp_dir(keel_osfs_t* fs, char* out_path, size_t capacity);

// 1. MemFs (in-memory backend for TestDomain)
#define KEEL_MEMFS_MAX_FILES 32
typedef struct {
    char path[64];
    uint8_t* data;
    size_t len;
    bool used;
} keel_memfs_entry_t;

typedef struct {
    keel_memfs_entry_t files[KEEL_MEMFS_MAX_FILES];
} keel_memfs_t;

void keel_memfs_init(keel_memfs_t* mfs);
void keel_memfs_destroy(keel_memfs_t* mfs);
keel_fs_t keel_memfs_as_fs(keel_memfs_t* mfs);

// 2. EmbedFs (read-only static embedded assets)
typedef struct {
    const char* path;
    const uint8_t* data;
    size_t len;
} keel_embed_entry_t;

typedef struct {
    const keel_embed_entry_t* entries;
    size_t count;
} keel_embedfs_t;

keel_fs_t keel_embedfs_as_fs(const keel_embedfs_t* efs);

// 3. SimFs (backed by test.sim 4KB atomic page SimStorage + AtomicFile commit/abort)
typedef struct {
    keel_sim_storage_t* storage;
} keel_simfs_t;

keel_fs_t keel_simfs_as_fs(keel_simfs_t* sfs);

// 4. MountFs (VFS prefix router over multiple Fs backends)
#define KEEL_MOUNTFS_MAX 8
typedef struct {
    char prefix[32];
    keel_fs_t target;
} keel_mount_entry_t;

typedef struct {
    keel_mount_entry_t mounts[KEEL_MOUNTFS_MAX];
    size_t count;
} keel_mountfs_t;

void keel_mountfs_init(keel_mountfs_t* m);
bool keel_mountfs_mount(keel_mountfs_t* m, const char* prefix, keel_fs_t target);
keel_fs_t keel_mountfs_as_fs(keel_mountfs_t* m);

#ifdef __cplusplus
}
#endif
