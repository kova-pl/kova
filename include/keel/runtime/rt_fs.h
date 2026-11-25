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

// Object-safe Fs capability vtable (implemented by OsFs, MemFs, EmbedFs, SimFs, MountFs)
typedef struct keel_fs {
    void* ctx;
    bool read_only;
    keel_io_err_t (*read_bounded)(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len);
    keel_io_err_t (*write_atomic)(void* ctx, bool read_only, keel_path_view_t path, const uint8_t* data, size_t len);
    keel_io_err_t (*remove_file)(void* ctx, bool read_only, keel_path_view_t path);
} keel_fs_t;

// Monotonic narrowing: returns a read-only view over any Fs backend
keel_fs_t keel_fs_read_only(keel_fs_t fs);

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
