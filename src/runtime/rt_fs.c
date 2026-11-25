#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_types.h"

#include <stdlib.h>
#include <string.h>

bool keel_path_has_traversal(keel_path_view_t pv) {
    if (!pv.ptr || pv.len == 0) return false;
    if (pv.ptr[0] == '/') return true;  // Absolute path escapes capability dir
    size_t i = 0;
    while (i < pv.len) {
        size_t start = i;
        while (i < pv.len && pv.ptr[i] != '/') ++i;
        size_t seg_len = i - start;
        if (seg_len == 2 && pv.ptr[start] == '.' && pv.ptr[start + 1] == '.') return true;
        if (i < pv.len && pv.ptr[i] == '/') ++i;
    }
    return false;
}

keel_io_err_t keel_path_validate(keel_path_view_t pv) {
    if (!pv.ptr || pv.len == 0) return KEEL_IO_INVALID_PATH;
    for (size_t i = 0; i < pv.len; ++i) {
        if (pv.ptr[i] == '\0') return KEEL_IO_INVALID_PATH;
    }
    if (!keel_utf8_validate((const uint8_t*)pv.ptr, pv.len)) return KEEL_IO_INVALID_PATH;
    if (keel_path_has_traversal(pv)) return KEEL_IO_PERMISSION_DENIED;
    return KEEL_IO_OK;
}

keel_fs_t keel_fs_read_only(keel_fs_t fs) {
    fs.read_only = true;
    return fs;
}

void keel_memfs_init(keel_memfs_t* mfs) { memset(mfs, 0, sizeof(*mfs)); }

void keel_memfs_destroy(keel_memfs_t* mfs) {
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        free(mfs->files[i].data);
        mfs->files[i].data = NULL;
        mfs->files[i].used = false;
    }
}

static keel_io_err_t memfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_memfs_t* mfs = (keel_memfs_t*)ctx;
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        if (mfs->files[i].used && strlen(mfs->files[i].path) == path.len &&
            memcmp(mfs->files[i].path, path.ptr, path.len) == 0) {
            if (mfs->files[i].len > max_bytes) return KEEL_IO_LIMIT_EXCEEDED;
            if (out_buf && mfs->files[i].len > 0) memcpy(out_buf, mfs->files[i].data, mfs->files[i].len);
            if (out_len) *out_len = mfs->files[i].len;
            return KEEL_IO_OK;
        }
    }
    return KEEL_IO_NOT_FOUND;
}

static keel_io_err_t memfs_write_atomic(void* ctx, bool read_only, keel_path_view_t path, const uint8_t* data, size_t len) {
    if (read_only) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    if (path.len >= 64) return KEEL_IO_INVALID_PATH;
    keel_memfs_t* mfs = (keel_memfs_t*)ctx;
    keel_memfs_entry_t* slot = NULL;
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        if (mfs->files[i].used && strlen(mfs->files[i].path) == path.len &&
            memcmp(mfs->files[i].path, path.ptr, path.len) == 0) {
            slot = &mfs->files[i];
            break;
        }
        if (!mfs->files[i].used && !slot) slot = &mfs->files[i];
    }
    if (!slot) return KEEL_IO_OTHER;
    uint8_t* copy = len > 0 ? (uint8_t*)malloc(len) : NULL;
    if (len > 0 && !copy) return KEEL_IO_OTHER;
    if (len > 0) memcpy(copy, data, len);
    free(slot->data);
    slot->data = copy;
    slot->len = len;
    memcpy(slot->path, path.ptr, path.len);
    slot->path[path.len] = '\0';
    slot->used = true;
    return KEEL_IO_OK;
}

static keel_io_err_t memfs_remove_file(void* ctx, bool read_only, keel_path_view_t path) {
    if (read_only) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_memfs_t* mfs = (keel_memfs_t*)ctx;
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        if (mfs->files[i].used && strlen(mfs->files[i].path) == path.len &&
            memcmp(mfs->files[i].path, path.ptr, path.len) == 0) {
            free(mfs->files[i].data);
            mfs->files[i].data = NULL;
            mfs->files[i].used = false;
            return KEEL_IO_OK;
        }
    }
    return KEEL_IO_NOT_FOUND;
}

keel_fs_t keel_memfs_as_fs(keel_memfs_t* mfs) {
    return (keel_fs_t){mfs, false, memfs_read_bounded, memfs_write_atomic, memfs_remove_file};
}

static keel_io_err_t embedfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    const keel_embedfs_t* efs = (const keel_embedfs_t*)ctx;
    for (size_t i = 0; i < efs->count; ++i) {
        if (strlen(efs->entries[i].path) == path.len &&
            memcmp(efs->entries[i].path, path.ptr, path.len) == 0) {
            if (efs->entries[i].len > max_bytes) return KEEL_IO_LIMIT_EXCEEDED;
            if (out_buf && efs->entries[i].len > 0) memcpy(out_buf, efs->entries[i].data, efs->entries[i].len);
            if (out_len) *out_len = efs->entries[i].len;
            return KEEL_IO_OK;
        }
    }
    return KEEL_IO_NOT_FOUND;
}

static keel_io_err_t embedfs_write_ro(void* ctx, bool ro, keel_path_view_t p, const uint8_t* d, size_t l) {
    (void)ctx; (void)ro; (void)p; (void)d; (void)l;
    return KEEL_IO_READ_ONLY;
}

static keel_io_err_t embedfs_remove_ro(void* ctx, bool ro, keel_path_view_t p) {
    (void)ctx; (void)ro; (void)p;
    return KEEL_IO_READ_ONLY;
}

keel_fs_t keel_embedfs_as_fs(const keel_embedfs_t* efs) {
    return (keel_fs_t){(void*)efs, true, embedfs_read_bounded, embedfs_write_ro, embedfs_remove_ro};
}

static keel_io_err_t simfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_simfs_t* sfs = (keel_simfs_t*)ctx;
    char name[32] = {0};
    if (path.len >= sizeof(name)) return KEEL_IO_INVALID_PATH;
    memcpy(name, path.ptr, path.len);
    for (size_t i = 0; i < sfs->storage->file_count; ++i) {
        if ((sfs->storage->files[i].exists_durable || sfs->storage->files[i].exists_pending) &&
            strcmp(sfs->storage->files[i].name, name) == 0) {
            uint8_t page[KEEL_SIM_PAGE_SIZE];
            keel_sim_storage_read_page(sfs->storage, (int)i, 0, page);
            size_t n = max_bytes < KEEL_SIM_PAGE_SIZE ? max_bytes : KEEL_SIM_PAGE_SIZE;
            if (out_buf) memcpy(out_buf, page, n);
            if (out_len) *out_len = n;
            return KEEL_IO_OK;
        }
    }
    return KEEL_IO_NOT_FOUND;
}

static keel_io_err_t simfs_write_atomic(void* ctx, bool read_only, keel_path_view_t path, const uint8_t* data, size_t len) {
    if (read_only) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_simfs_t* sfs = (keel_simfs_t*)ctx;
    char name[32] = {0};
    if (path.len >= sizeof(name) || len > KEEL_SIM_PAGE_SIZE) return KEEL_IO_INVALID_PATH;
    memcpy(name, path.ptr, path.len);
    int fd = keel_sim_storage_create(sfs->storage, name);
    if (fd < 0) return KEEL_IO_OTHER;
    uint8_t page[KEEL_SIM_PAGE_SIZE];
    memset(page, 0, sizeof(page));
    if (len > 0) memcpy(page, data, len);
    keel_sim_storage_write_page(sfs->storage, fd, 0, page);
    // AtomicFile.commit(): sync_data -> sync_dir!
    keel_sim_storage_fsync_file(sfs->storage, fd);
    keel_sim_storage_fsync_dir(sfs->storage);
    return KEEL_IO_OK;
}

static keel_io_err_t simfs_remove(void* ctx, bool read_only, keel_path_view_t path) {
    (void)ctx;
    if (read_only) return KEEL_IO_READ_ONLY;
    return keel_path_validate(path);
}

keel_fs_t keel_simfs_as_fs(keel_simfs_t* sfs) {
    return (keel_fs_t){sfs, false, simfs_read_bounded, simfs_write_atomic, simfs_remove};
}

void keel_mountfs_init(keel_mountfs_t* m) { memset(m, 0, sizeof(*m)); }

bool keel_mountfs_mount(keel_mountfs_t* m, const char* prefix, keel_fs_t target) {
    if (!m || !prefix || m->count >= KEEL_MOUNTFS_MAX) return false;
    strncpy(m->mounts[m->count].prefix, prefix, sizeof(m->mounts[m->count].prefix) - 1);
    m->mounts[m->count].target = target;
    m->count++;
    return true;
}

static bool mountfs_resolve(keel_mountfs_t* m, keel_path_view_t path, keel_fs_t* out_fs, keel_path_view_t* out_rel) {
    for (size_t i = 0; i < m->count; ++i) {
        size_t plen = strlen(m->mounts[i].prefix);
        if (path.len > plen && memcmp(path.ptr, m->mounts[i].prefix, plen) == 0 && path.ptr[plen] == '/') {
            *out_fs = m->mounts[i].target;
            out_rel->ptr = path.ptr + plen + 1;
            out_rel->len = path.len - plen - 1;
            return true;
        }
    }
    return false;
}

static keel_io_err_t mountfs_read(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.read_bounded(target.ctx, rel, out_buf, max_bytes, out_len);
}

static keel_io_err_t mountfs_write(void* ctx, bool ro, keel_path_view_t path, const uint8_t* data, size_t len) {
    if (ro) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.write_atomic(target.ctx, target.read_only, rel, data, len);
}

static keel_io_err_t mountfs_remove(void* ctx, bool ro, keel_path_view_t path) {
    if (ro) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.remove_file(target.ctx, target.read_only, rel);
}

keel_fs_t keel_mountfs_as_fs(keel_mountfs_t* m) {
    return (keel_fs_t){m, false, mountfs_read, mountfs_write, mountfs_remove};
}

/* Keel FFI-callable std.fs runtime wrappers */
int64_t keel_fs_check_path(const char* path) {
    if (!path) return (int64_t)KEEL_IO_INVALID_PATH;
    keel_path_view_t pv = {path, strlen(path)};
    return (int64_t)keel_path_validate(pv);
}

int64_t keel_fs_mem_new(void) {
    keel_memfs_t* mfs = (keel_memfs_t*)calloc(1, sizeof(keel_memfs_t));
    if (mfs) keel_memfs_init(mfs);
    return (int64_t)(intptr_t)mfs;
}

int64_t keel_fs_mem_write_str(int64_t handle, const char* path, const char* content, int64_t read_only) {
    keel_memfs_t* mfs = (keel_memfs_t*)(intptr_t)handle;
    if (!mfs || !path || !content) return (int64_t)KEEL_IO_INVALID_PATH;
    keel_fs_t fs = keel_memfs_as_fs(mfs);
    if (read_only != 0) fs = keel_fs_read_only(fs);
    keel_path_view_t pv = {path, strlen(path)};
    return (int64_t)fs.write_atomic(fs.ctx, fs.read_only, pv, (const uint8_t*)content, strlen(content));
}

int64_t keel_fs_mem_read_len(int64_t handle, const char* path) {
    keel_memfs_t* mfs = (keel_memfs_t*)(intptr_t)handle;
    if (!mfs || !path) return -1;
    keel_fs_t fs = keel_memfs_as_fs(mfs);
    keel_path_view_t pv = {path, strlen(path)};
    uint8_t buf[256];
    size_t out_len = 0;
    keel_io_err_t err = fs.read_bounded(fs.ctx, pv, buf, sizeof(buf), &out_len);
    return err == KEEL_IO_OK ? (int64_t)out_len : -(int64_t)err;
}

void keel_fs_mem_free(int64_t handle) {
    keel_memfs_t* mfs = (keel_memfs_t*)(intptr_t)handle;
    if (!mfs) return;
    keel_memfs_destroy(mfs);
    free(mfs);
}

