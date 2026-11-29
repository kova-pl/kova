#pragma once

#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_sim.h"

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
 * Operations report KEEL_IO_PERMISSION_DENIED when that capability is absent. */
typedef struct keel_fs {
    void* ctx;
    bool read_only;
    keel_io_err_t (*read_bounded)(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len);
    keel_io_err_t (*write_atomic)(void* ctx, bool read_only, keel_path_view_t path, const uint8_t* data, size_t len);
    keel_io_err_t (*remove_file)(void* ctx, bool read_only, keel_path_view_t path);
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

enum {
    KEEL_FS_KIND_FILE = 1,
    KEEL_FS_KIND_DIRECTORY = 2,
    KEEL_FS_KIND_OTHER = 3,
};

typedef struct {
    int64_t kind;
    int64_t size;
    int64_t mode;
    int64_t mtime_ns;
} keel_fs_stat_t;

keel_io_err_t keel_osfs_init(keel_osfs_t* fs, const char* root_path);
void keel_osfs_destroy(keel_osfs_t* fs);
/* Open a descendant directory as an independent capability rooted at it. */
keel_io_err_t keel_osfs_open_dir(keel_osfs_t* fs, keel_path_view_t path, keel_osfs_t* out);
/* Metadata never follows the leaf link and rejects links in the path. */
keel_io_err_t keel_osfs_stat(keel_osfs_t* fs, keel_path_view_t path, keel_fs_stat_t* out);
/* Atomic replacement flushes the new file before publishing its directory
 * entry. Crash persistence of the directory entry is filesystem-dependent. */
keel_fs_t keel_osfs_as_fs(keel_osfs_t* fs);
/* Positional operations report progress via out_n. Reads can end at EOF;
 * writes create a missing file and can extend it. */
keel_io_err_t keel_osfs_read_at(keel_osfs_t* fs, keel_path_view_t path, uint64_t offset,
                               uint8_t* data, size_t len, size_t* out_n);
keel_io_err_t keel_osfs_write_at(keel_osfs_t* fs, keel_path_view_t path, uint64_t offset,
                                const uint8_t* data, size_t len, size_t* out_n);
keel_io_err_t keel_osfs_mkdir_all(keel_osfs_t* fs, keel_path_view_t path);
/* Remove a regular file or empty directory within the capability. */
keel_io_err_t keel_osfs_remove(keel_osfs_t* fs, keel_path_view_t path);
/* Creates a unique direct child of the root and returns its relative name. */
keel_io_err_t keel_osfs_temp_dir(keel_osfs_t* fs, char* out_path, size_t capacity);

/* Lazy, descriptor-relative walk. Paths are relative to the capability root.
 * The root itself is not yielded. Direct children have depth 1. Symbolic
 * links and other escaping entries are skipped. */
typedef struct keel_osfs_walk keel_osfs_walk_t;
keel_io_err_t keel_osfs_walk_create(keel_osfs_t* fs, keel_path_view_t root, int64_t max_depth,
                                    bool gitignore, keel_osfs_walk_t** out);
/* Returns 1 for an entry, 0 at the end, or a negated KEEL_IO_* error. */
int32_t keel_osfs_walk_next(keel_osfs_walk_t* walk);
const char* keel_osfs_walk_path(const keel_osfs_walk_t* walk);
int64_t keel_osfs_walk_kind(const keel_osfs_walk_t* walk);
int64_t keel_osfs_walk_depth(const keel_osfs_walk_t* walk);
void keel_osfs_walk_destroy(keel_osfs_walk_t* walk);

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
