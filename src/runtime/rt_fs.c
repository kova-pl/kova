#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_types.h"

#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdatomic.h>
#include <string.h>

#if defined(_WIN32)
#include <windows.h>
#include <winternl.h>
#include <wchar.h>
#else
#include <dirent.h>
#include <fnmatch.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#if defined(__linux__)
#include <linux/openat2.h>
#include <sys/random.h>
#include <sys/syscall.h>
#elif defined(__APPLE__)
#include <sys/param.h>
#endif
#endif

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

static keel_io_err_t fs_write_read_only(void* ctx, bool ro, keel_path_view_t p,
                                        const uint8_t* d, size_t len) {
    (void)ctx; (void)ro; (void)p; (void)d; (void)len;
    return KEEL_IO_READ_ONLY;
}

static keel_io_err_t fs_remove_read_only(void* ctx, bool ro, keel_path_view_t p) {
    (void)ctx; (void)ro; (void)p;
    return KEEL_IO_READ_ONLY;
}

keel_fs_t keel_fs_read_only(keel_fs_t fs) {
    fs.read_only = true;
    fs.write_atomic = fs_write_read_only;
    fs.remove_file = fs_remove_read_only;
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
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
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
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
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
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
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
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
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

keel_fs_t keel_embedfs_as_fs(const keel_embedfs_t* efs) {
    return (keel_fs_t){(void*)efs, true, embedfs_read_bounded, fs_write_read_only, fs_remove_read_only};
}

static keel_io_err_t simfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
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
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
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
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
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
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.read_bounded(target.ctx, rel, out_buf, max_bytes, out_len);
}

static keel_io_err_t mountfs_write(void* ctx, bool ro, keel_path_view_t path, const uint8_t* data, size_t len) {
    if (ro) return KEEL_IO_READ_ONLY;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.write_atomic(target.ctx, target.read_only, rel, data, len);
}

static keel_io_err_t mountfs_remove(void* ctx, bool ro, keel_path_view_t path) {
    if (ro) return KEEL_IO_READ_ONLY;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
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

/* OsFs resolves by directory capability. Each backend rejects links before
 * opening data or descending, and mutations are relative to the held parent. */
#if defined(_WIN32)
typedef HANDLE osfs_handle_t;
#define OSFS_BAD_HANDLE INVALID_HANDLE_VALUE

typedef NTSTATUS (NTAPI *osfs_nt_create_t)(PHANDLE, ACCESS_MASK, POBJECT_ATTRIBUTES,
    PIO_STATUS_BLOCK, PLARGE_INTEGER, ULONG, ULONG, ULONG, ULONG, PVOID, ULONG);
typedef NTSTATUS (NTAPI *osfs_nt_set_info_t)(HANDLE, PIO_STATUS_BLOCK, PVOID, ULONG, ULONG);
typedef ULONG (NTAPI *osfs_nt_error_t)(NTSTATUS);

struct keel_osfs_root {
    osfs_handle_t handle;
    atomic_size_t refs;
    wchar_t* canonical;
    size_t canonical_len;
    osfs_nt_create_t create;
    osfs_nt_set_info_t set_info;
    osfs_nt_error_t error;
};

/* Native file dispositions, open options, and FILE_INFORMATION_CLASS values
 * used by the handle-relative Win32 backend. */
enum {
    OSFS_NT_OPEN = 1,
    OSFS_NT_CREATE = 2,
    OSFS_NT_OPEN_IF = 3,
    OSFS_NT_DIRECTORY = 0x00000001,
    OSFS_NT_SYNC = 0x00000020,
    OSFS_NT_OPEN_REPARSE = 0x00200000,
    OSFS_NT_OBJ_IGNORE_CASE = 0x00000040,
    OSFS_NT_OBJ_DONT_REPARSE = 0x00001000,
    OSFS_NT_RENAME = 10,
    OSFS_NT_RENAME_EX = 65,
    OSFS_NT_RENAME_REPLACE = 1,
    OSFS_NT_RENAME_POSIX = 2,
};

static keel_io_err_t osfs_error(DWORD error) {
    switch (error) {
        case ERROR_FILE_NOT_FOUND:
        case ERROR_PATH_NOT_FOUND: return KEEL_IO_NOT_FOUND;
        case ERROR_ACCESS_DENIED:
        case ERROR_CANT_ACCESS_FILE:
        case ERROR_SHARING_VIOLATION: return KEEL_IO_PERMISSION_DENIED;
        case ERROR_WRITE_PROTECT: return KEEL_IO_READ_ONLY;
        case ERROR_INVALID_NAME:
        case ERROR_FILENAME_EXCED_RANGE: return KEEL_IO_INVALID_PATH;
        case ERROR_ALREADY_EXISTS:
        case ERROR_FILE_EXISTS: return KEEL_IO_WOULD_BLOCK;
        default: return KEEL_IO_OTHER;
    }
}

static void osfs_close(osfs_handle_t handle) {
    CloseHandle(handle);
}

static wchar_t* osfs_canonical_path(osfs_handle_t handle);

static osfs_handle_t osfs_dup_handle(osfs_handle_t handle) {
    HANDLE duplicate = INVALID_HANDLE_VALUE;
    if (!DuplicateHandle(GetCurrentProcess(), handle, GetCurrentProcess(), &duplicate,
                         0, FALSE, DUPLICATE_SAME_ACCESS))
        return OSFS_BAD_HANDLE;
    return duplicate;
}

static osfs_handle_t osfs_reopen_directory(osfs_handle_t handle) {
    return osfs_dup_handle(handle);
}

static keel_io_err_t osfs_root_adopt(keel_osfs_root_t* root, const keel_osfs_root_t* parent,
                                     osfs_handle_t handle) {
    root->handle = handle;
    atomic_init(&root->refs, 1);
    root->create = parent->create;
    root->set_info = parent->set_info;
    root->error = parent->error;
    root->canonical = osfs_canonical_path(handle);
    if (!root->canonical) return KEEL_IO_OTHER;
    root->canonical_len = wcslen(root->canonical);
    return KEEL_IO_OK;
}

static void osfs_load_proc(HMODULE module, const char* name, void* destination) {
    FARPROC symbol = GetProcAddress(module, name);
    memcpy(destination, &symbol, sizeof(symbol));
}

static wchar_t* osfs_canonical_path(osfs_handle_t handle) {
    DWORD capacity = GetFinalPathNameByHandleW(handle, NULL, 0, FILE_NAME_NORMALIZED);
    if (!capacity) return NULL;
    wchar_t* path = calloc(capacity, sizeof(*path));
    if (!path) return NULL;
    DWORD len = GetFinalPathNameByHandleW(handle, path, capacity, FILE_NAME_NORMALIZED);
    if (len && len < capacity) return path;
    free(path);
    return NULL;
}

static keel_io_err_t osfs_checked_type(osfs_handle_t handle, bool* is_dir) {
    FILE_ATTRIBUTE_TAG_INFO attr;
    if (!GetFileInformationByHandleEx(handle, FileAttributeTagInfo, &attr, sizeof(attr)))
        return osfs_error(GetLastError());
    if ((attr.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) || GetFileType(handle) != FILE_TYPE_DISK)
        return KEEL_IO_PERMISSION_DENIED;
    *is_dir = (attr.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0;
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_configure_root(keel_osfs_root_t* root, const char* path) {
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    if (!ntdll) return KEEL_IO_OTHER;
    osfs_load_proc(ntdll, "NtCreateFile", &root->create);
    osfs_load_proc(ntdll, "NtSetInformationFile", &root->set_info);
    osfs_load_proc(ntdll, "RtlNtStatusToDosError", &root->error);
    if (!root->create || !root->set_info || !root->error) return KEEL_IO_OTHER;

    int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, NULL, 0);
    if (!length) return KEEL_IO_INVALID_PATH;
    wchar_t* wide = malloc((size_t)length * sizeof(*wide));
    if (!wide) return KEEL_IO_OTHER;
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, wide, length)) {
        free(wide);
        return KEEL_IO_INVALID_PATH;
    }
    root->handle = CreateFileW(wide, FILE_TRAVERSE | FILE_READ_ATTRIBUTES, FILE_SHARE_READ,
                              NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS |
                              FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    DWORD error = GetLastError();
    free(wide);
    if (root->handle == OSFS_BAD_HANDLE) return osfs_error(error);

    bool is_dir;
    keel_io_err_t status = osfs_checked_type(root->handle, &is_dir);
    if (status != KEEL_IO_OK) return status;
    if (!is_dir) return KEEL_IO_INVALID_PATH;
    root->canonical = osfs_canonical_path(root->handle);
    if (!root->canonical) return KEEL_IO_OTHER;
    root->canonical_len = wcslen(root->canonical);
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_nt_child(keel_osfs_root_t* root, osfs_handle_t parent, const char* name,
                                  ACCESS_MASK access, ULONG sharing, ULONG disposition,
                                  ULONG options, osfs_handle_t* out, bool* is_dir) {
    wchar_t wide[256];
    int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, name, -1, wide, 256);
    if (!length) return KEEL_IO_INVALID_PATH;
    UNICODE_STRING relative = {
        .Length = (USHORT)((length - 1) * sizeof(*wide)),
        .MaximumLength = (USHORT)(length * sizeof(*wide)),
        .Buffer = wide,
    };
    OBJECT_ATTRIBUTES obj = {
        .Length = sizeof(obj),
        .RootDirectory = parent,
        .ObjectName = &relative,
        .Attributes = OSFS_NT_OBJ_IGNORE_CASE | OSFS_NT_OBJ_DONT_REPARSE,
    };
    IO_STATUS_BLOCK io;
    osfs_handle_t handle;
    NTSTATUS status = root->create(&handle, access | SYNCHRONIZE | FILE_READ_ATTRIBUTES, &obj,
                                  &io, NULL, FILE_ATTRIBUTE_NORMAL, sharing, disposition,
                                  options | OSFS_NT_SYNC, NULL, 0);
    if (status < 0) {
        /* STATUS_REPARSE_POINT_ENCOUNTERED from the no-reparse object flag. */
        if ((ULONG)status == 0xC000050BUL) return KEEL_IO_PERMISSION_DENIED;
        return osfs_error(root->error(status));
    }

    keel_io_err_t result = osfs_checked_type(handle, is_dir);
    /* Validate paths on pinned directory handles. A regular file's name can
     * disappear after open because a writer may atomically replace it. Its
     * handle is still usable and was obtained relative to a checked parent. */
    if (result == KEEL_IO_OK && *is_dir) {
        wchar_t* canonical = osfs_canonical_path(handle);
        size_t prefix = root->canonical_len;
        if (!canonical || wcsncmp(canonical, root->canonical, prefix) != 0 ||
            !canonical[prefix] ||
            (root->canonical[prefix - 1] != L'\\' && canonical[prefix] != L'\\'))
            result = KEEL_IO_PERMISSION_DENIED;
        free(canonical);
    }
    if (result == KEEL_IO_OK) {
        *out = handle;
    } else {
        if (disposition == OSFS_NT_CREATE && (access & DELETE)) {
            FILE_DISPOSITION_INFO info = {TRUE};
            SetFileInformationByHandle(handle, FileDispositionInfo, &info, sizeof(info));
        }
        osfs_close(handle);
    }
    return result;
}

static keel_io_err_t osfs_open_dir(keel_osfs_root_t* root, osfs_handle_t parent,
                                 const char* name, const char* relative, osfs_handle_t* out) {
    (void)relative;
    bool is_dir;
    /* Keep each directory pinned with sharing that excludes deletion and
     * opening it for writes while we use it for relative name resolution. */
    keel_io_err_t result = osfs_nt_child(root, parent, name, FILE_TRAVERSE, FILE_SHARE_READ,
                                       OSFS_NT_OPEN, OSFS_NT_OPEN_REPARSE, out, &is_dir);
    if (result == KEEL_IO_OK && !is_dir) {
        osfs_close(*out);
        result = KEEL_IO_INVALID_PATH;
    }
    return result;
}

static keel_io_err_t osfs_create_dir(keel_osfs_root_t* root, osfs_handle_t parent, const char* name) {
    osfs_handle_t child;
    bool is_dir;
    keel_io_err_t result = osfs_nt_child(root, parent, name, FILE_TRAVERSE, FILE_SHARE_READ,
                                       OSFS_NT_CREATE, OSFS_NT_DIRECTORY, &child, &is_dir);
    if (result == KEEL_IO_OK) osfs_close(child);
    return result;
}

static keel_io_err_t osfs_open_file(keel_osfs_root_t* root, osfs_handle_t parent, const char* name,
                                  const char* relative, bool write, bool exclusive, osfs_handle_t* out) {
    (void)relative;
    bool is_dir;
    ACCESS_MASK access = write ? FILE_WRITE_DATA | FILE_APPEND_DATA : FILE_READ_DATA;
    if (exclusive) access |= DELETE;
    ULONG sharing = exclusive ? FILE_SHARE_READ : FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE;
    ULONG disposition = exclusive ? OSFS_NT_CREATE : (write ? OSFS_NT_OPEN_IF : OSFS_NT_OPEN);
    keel_io_err_t result = osfs_nt_child(root, parent, name, access, sharing, disposition,
                                       OSFS_NT_OPEN_REPARSE, out, &is_dir);
    if (result == KEEL_IO_OK && is_dir) {
        osfs_close(*out);
        result = KEEL_IO_INVALID_PATH;
    }
    return result;
}

static keel_io_err_t osfs_target(keel_osfs_root_t* root, osfs_handle_t parent, char* relative,
                                const char* name, bool allow_dir, bool remove) {
    (void)relative;
    osfs_handle_t handle;
    bool is_dir;
    keel_io_err_t result = osfs_nt_child(root, parent, name, remove ? DELETE : 0,
                                       FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                       OSFS_NT_OPEN, OSFS_NT_OPEN_REPARSE, &handle, &is_dir);
    if (result != KEEL_IO_OK) return result;
    if (is_dir && !allow_dir) result = KEEL_IO_INVALID_PATH;
    else if (remove) {
        FILE_DISPOSITION_INFO info = {TRUE};
        if (!SetFileInformationByHandle(handle, FileDispositionInfo, &info, sizeof(info)))
            result = osfs_error(GetLastError());
    }
    osfs_close(handle);
    return result;
}

static keel_io_err_t osfs_read_chunk(osfs_handle_t file, uint64_t offset, uint8_t* data,
                                     size_t len, size_t* count) {
    LARGE_INTEGER position;
    position.QuadPart = (LONGLONG)offset;
    if (!SetFilePointerEx(file, position, NULL, FILE_BEGIN)) return osfs_error(GetLastError());
    DWORD n;
    if (!ReadFile(file, data, (DWORD)len, &n, NULL)) {
        DWORD error = GetLastError();
        if (error != ERROR_HANDLE_EOF) return osfs_error(error);
        n = 0;
    }
    *count = n;
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_write_chunk(osfs_handle_t file, uint64_t offset, const uint8_t* data,
                                      size_t len, size_t* count) {
    LARGE_INTEGER position;
    position.QuadPart = (LONGLONG)offset;
    if (!SetFilePointerEx(file, position, NULL, FILE_BEGIN)) return osfs_error(GetLastError());
    DWORD n;
    if (!WriteFile(file, data, (DWORD)len, &n, NULL)) return osfs_error(GetLastError());
    *count = n;
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_file_size(osfs_handle_t file, uint64_t* size) {
    LARGE_INTEGER length;
    if (!GetFileSizeEx(file, &length)) return osfs_error(GetLastError());
    *size = (uint64_t)length.QuadPart;
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_flush(osfs_handle_t file) {
    return FlushFileBuffers(file) ? KEEL_IO_OK : osfs_error(GetLastError());
}

static keel_io_err_t osfs_discard_temp(keel_osfs_root_t* root, osfs_handle_t file,
                                       osfs_handle_t parent, const char* temp_name,
                                       char* relative, const char* name) {
    (void)root;
    (void)parent;
    (void)temp_name;
    (void)relative;
    (void)name;
    FILE_DISPOSITION_INFO info = {TRUE};
    SetFileInformationByHandle(file, FileDispositionInfo, &info, sizeof(info));
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_replace(keel_osfs_root_t* root, osfs_handle_t file, osfs_handle_t parent,
                                  const char* temp_name, char* relative, const char* name) {
    (void)temp_name;
    (void)relative;
    struct {
        union { BOOLEAN replace; ULONG flags; } mode;
        HANDLE parent;
        ULONG name_bytes;
        wchar_t name[256];
    } rename_info = {0};
    int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, name, -1, rename_info.name, 256);
    if (!length) return KEEL_IO_INVALID_PATH;
    rename_info.parent = parent;
    rename_info.name_bytes = (ULONG)((length - 1) * sizeof(wchar_t));
    rename_info.mode.flags = OSFS_NT_RENAME_REPLACE | OSFS_NT_RENAME_POSIX;
    IO_STATUS_BLOCK io;
    NTSTATUS status = root->set_info(file, &io, &rename_info, sizeof(rename_info), OSFS_NT_RENAME_EX);
    if (status >= 0) return KEEL_IO_OK;
    DWORD error = root->error(status);
    if (error == ERROR_INVALID_PARAMETER || error == ERROR_INVALID_FUNCTION ||
        error == ERROR_NOT_SUPPORTED || error == ERROR_INVALID_LEVEL) {
        rename_info.mode.flags = 0;
        rename_info.mode.replace = TRUE;
        status = root->set_info(file, &io, &rename_info, sizeof(rename_info), OSFS_NT_RENAME);
        if (status >= 0) return KEEL_IO_OK;
        error = root->error(status);
    }
    return osfs_error(error);
}

static bool osfs_entropy(uint64_t* value) {
    typedef BOOLEAN (WINAPI *osfs_random_fn_t)(PVOID, ULONG);
    HMODULE module = LoadLibraryExW(L"advapi32.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!module) return false;
    osfs_random_fn_t random;
    osfs_load_proc(module, "SystemFunction036", &random);
    bool ok = random && random(value, sizeof(*value));
    FreeLibrary(module);
    return ok;
}

#else
typedef int osfs_handle_t;
#define OSFS_BAD_HANDLE (-1)

struct keel_osfs_root {
    osfs_handle_t handle;
    atomic_size_t refs;
#if defined(__APPLE__)
    char canonical[MAXPATHLEN];
    size_t canonical_len;
#endif
};

static keel_io_err_t osfs_error(int error) {
    switch (error) {
        case ENOENT: return KEEL_IO_NOT_FOUND;
        case EACCES:
        case EPERM:
        case ELOOP:
        case EXDEV:
        case ENOTDIR: return KEEL_IO_PERMISSION_DENIED;
        case EROFS: return KEEL_IO_READ_ONLY;
        case ENAMETOOLONG:
        case EISDIR: return KEEL_IO_INVALID_PATH;
        case EEXIST: return KEEL_IO_WOULD_BLOCK;
        default: return KEEL_IO_OTHER;
    }
}

static void osfs_close(osfs_handle_t handle) {
    close(handle);
}

static osfs_handle_t osfs_reopen_directory(osfs_handle_t handle) {
    int reopened;
    do {
        reopened = openat(handle, ".", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    } while (reopened < 0 && errno == EINTR);
    return reopened;
}

static keel_io_err_t osfs_root_adopt(keel_osfs_root_t* root, const keel_osfs_root_t* parent,
                                     osfs_handle_t handle) {
    (void)parent;
    root->handle = handle;
    atomic_init(&root->refs, 1);
#if defined(__APPLE__)
    if (fcntl(handle, F_GETPATH, root->canonical) != 0) return osfs_error(errno);
    root->canonical_len = strlen(root->canonical);
#endif
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_configure_root(keel_osfs_root_t* root, const char* path) {
    do {
        root->handle = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    } while (root->handle < 0 && errno == EINTR);
    if (root->handle < 0) return osfs_error(errno);
#if defined(__APPLE__)
    if (fcntl(root->handle, F_GETPATH, root->canonical) != 0) return osfs_error(errno);
    root->canonical_len = strlen(root->canonical);
#endif
    return KEEL_IO_OK;
}

#if defined(__linux__)
static int osfs_open_beneath(osfs_handle_t root, const char* relative, int flags, mode_t mode) {
    const struct open_how how = {
        .flags = (uint64_t)flags,
        .mode = mode,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS,
    };
    int fd;
    do {
        fd = (int)syscall(SYS_openat2, root, relative, &how, sizeof(how));
    } while (fd < 0 && errno == EINTR);
    if (fd < 0 && errno == EAGAIN) errno = EACCES;
    return fd;
}
#endif

static keel_io_err_t osfs_check_parent(keel_osfs_root_t* root, osfs_handle_t parent,
                                      char* relative, const char* name) {
#if defined(__APPLE__)
    (void)relative;
    (void)name;
    /* Darwin lacks openat2. Check the live handle immediately before the
     * leaf operation to narrow the concurrent-move window as far as the
     * kernel permits. */
    char canonical[MAXPATHLEN];
    size_t prefix = root->canonical_len;
    if (fcntl(parent, F_GETPATH, canonical) != 0 ||
        strncmp(canonical, root->canonical, prefix) != 0 ||
        (canonical[prefix] && canonical[prefix] != '/' && root->canonical[prefix - 1] != '/'))
        return KEEL_IO_PERMISSION_DENIED;
#elif defined(__linux__)
    if (parent == root->handle) return KEEL_IO_OK;
    /* Name-based mutations require a parent descriptor. Re-resolve its
     * full prefix from the root and confirm it still names that directory. */
    size_t split = (size_t)(name - relative) - 1;
    relative[split] = '\0';
    int resolved = osfs_open_beneath(root->handle, relative, O_RDONLY | O_DIRECTORY | O_CLOEXEC, 0);
    int error = errno;
    relative[split] = '/';
    if (resolved < 0)
        return error == ENOSYS ? KEEL_IO_OK : KEEL_IO_PERMISSION_DENIED;
    struct stat actual, expected;
    bool same = fstat(parent, &actual) == 0 && fstat(resolved, &expected) == 0 &&
                actual.st_dev == expected.st_dev && actual.st_ino == expected.st_ino;
    osfs_close(resolved);
    if (!same) return KEEL_IO_PERMISSION_DENIED;
#else
    (void)root;
    (void)parent;
    (void)relative;
    (void)name;
#endif
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_open_dir(keel_osfs_root_t* root, osfs_handle_t parent,
                                 const char* name, const char* relative, osfs_handle_t* out) {
    int flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;
#if defined(__linux__)
    *out = osfs_open_beneath(root->handle, relative, flags, 0);
    if (*out >= 0 || errno != ENOSYS) return *out < 0 ? osfs_error(errno) : KEEL_IO_OK;
#elif defined(__APPLE__)
    (void)relative;
    keel_io_err_t confinement = osfs_check_parent(root, parent, NULL, NULL);
    if (confinement != KEEL_IO_OK) return confinement;
#else
    (void)root;
    (void)relative;
#endif
    do {
        *out = openat(parent, name, flags);
    } while (*out < 0 && errno == EINTR);
    return *out < 0 ? osfs_error(errno) : KEEL_IO_OK;
}

static keel_io_err_t osfs_create_dir(keel_osfs_root_t* root, osfs_handle_t parent, const char* name) {
#if defined(__APPLE__)
    keel_io_err_t result = osfs_check_parent(root, parent, NULL, NULL);
    if (result != KEEL_IO_OK) return result;
#else
    (void)root;
#endif
    return mkdirat(parent, name, 0700) == 0 ? KEEL_IO_OK : osfs_error(errno);
}

bool keel_osfs_same_file_entry(int file, int parent, const char* name) {
    struct stat st_open, st_entry;
    return fstat(file, &st_open) == 0 &&
           fstatat(parent, name, &st_entry, AT_SYMLINK_NOFOLLOW) == 0 &&
           st_open.st_dev == st_entry.st_dev && st_open.st_ino == st_entry.st_ino;
}

static keel_io_err_t osfs_open_file(keel_osfs_root_t* root, osfs_handle_t parent, const char* name,
                                  const char* relative, bool write, bool exclusive, osfs_handle_t* out) {
    int flags = O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK;
    flags |= write ? O_WRONLY | O_CREAT : O_RDONLY;
    if (exclusive) flags |= O_EXCL;
    int file;
#if defined(__linux__)
    file = osfs_open_beneath(relative ? root->handle : parent, relative ? relative : name,
                             flags, write ? 0600 : 0);
    if (file < 0 && errno != ENOSYS) return osfs_error(errno);
    if (file < 0)
#else
    (void)relative;
#if defined(__APPLE__)
    keel_io_err_t confinement = osfs_check_parent(root, parent, NULL, NULL);
    if (confinement != KEEL_IO_OK) return confinement;
#else
    (void)root;
#endif
#endif
    do {
        file = openat(parent, name, flags, 0600);
    } while (file < 0 && errno == EINTR);
    if (file < 0) return osfs_error(errno);
    struct stat stat;
    keel_io_err_t result = KEEL_IO_OK;
    if (fstat(file, &stat) != 0) result = osfs_error(errno);
    else if (!S_ISREG(stat.st_mode)) result = KEEL_IO_INVALID_PATH;
    if (result == KEEL_IO_OK) {
        *out = file;
    } else {
        osfs_close(file);
    }
    return result;
}

static keel_io_err_t osfs_target(keel_osfs_root_t* root, osfs_handle_t parent, char* relative,
                                const char* name, bool allow_dir, bool remove) {
    keel_io_err_t result = osfs_check_parent(root, parent, relative, name);
    if (result != KEEL_IO_OK) return result;
    struct stat stat;
    if (fstatat(parent, name, &stat, AT_SYMLINK_NOFOLLOW) != 0) return osfs_error(errno);
    if (S_ISLNK(stat.st_mode)) return KEEL_IO_PERMISSION_DENIED;
    bool is_dir = S_ISDIR(stat.st_mode);
    if (!S_ISREG(stat.st_mode) && !(is_dir && allow_dir)) return KEEL_IO_INVALID_PATH;
    /* unlinkat acts on the entry itself even if a racing writer substitutes
     * a symlink after fstatat. */
    if (remove) {
        result = osfs_check_parent(root, parent, relative, name);
        if (result != KEEL_IO_OK) return result;
        if (unlinkat(parent, name, is_dir ? AT_REMOVEDIR : 0) != 0) return osfs_error(errno);
    }
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_read_chunk(osfs_handle_t file, uint64_t offset, uint8_t* data,
                                     size_t len, size_t* count) {
    ssize_t n;
    do {
        n = pread(file, data, len, (off_t)offset);
    } while (n < 0 && errno == EINTR);
    if (n < 0) return osfs_error(errno);
    *count = (size_t)n;
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_write_chunk(osfs_handle_t file, uint64_t offset, const uint8_t* data,
                                      size_t len, size_t* count) {
    ssize_t n;
    do {
        n = pwrite(file, data, len, (off_t)offset);
    } while (n < 0 && errno == EINTR);
    if (n < 0) return osfs_error(errno);
    *count = (size_t)n;
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_file_size(osfs_handle_t file, uint64_t* size) {
    struct stat stat;
    if (fstat(file, &stat) != 0) return osfs_error(errno);
    *size = (uint64_t)stat.st_size;
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_flush(osfs_handle_t file) {
    int result;
    do {
        result = fsync(file);
    } while (result < 0 && errno == EINTR);
    return result == 0 ? KEEL_IO_OK : osfs_error(errno);
}

static keel_io_err_t osfs_check_temp(keel_osfs_root_t* root, osfs_handle_t file,
                                     osfs_handle_t parent, const char* temp_name,
                                     char* relative, const char* name) {
    keel_io_err_t result = osfs_check_parent(root, parent, relative, name);
    if (result != KEEL_IO_OK) return result;
    return keel_osfs_same_file_entry(file, parent, temp_name)
        ? KEEL_IO_OK : KEEL_IO_PERMISSION_DENIED;
}

static keel_io_err_t osfs_discard_temp(keel_osfs_root_t* root, osfs_handle_t file,
                                       osfs_handle_t parent, const char* temp_name,
                                       char* relative, const char* name) {
    keel_io_err_t result = osfs_check_temp(root, file, parent, temp_name, relative, name);
    if (result != KEEL_IO_OK) return result;
    return unlinkat(parent, temp_name, 0) == 0 ? KEEL_IO_OK : osfs_error(errno);
}

static keel_io_err_t osfs_replace(keel_osfs_root_t* root, osfs_handle_t file, osfs_handle_t parent,
                                  const char* temp_name, char* relative, const char* name) {
    keel_io_err_t result = osfs_check_temp(root, file, parent, temp_name, relative, name);
    if (result != KEEL_IO_OK) return result;
    return renameat(parent, temp_name, parent, name) == 0 ? KEEL_IO_OK : osfs_error(errno);
}

static bool osfs_entropy(uint64_t* value) {
#if defined(__linux__)
    return getentropy(value, sizeof(*value)) == 0;
#else
    arc4random_buf(value, sizeof(*value));
    return true;
#endif
}
#endif

#if !defined(_WIN32)
static void osfs_root_retain(keel_osfs_root_t* root) {
    atomic_fetch_add_explicit(&root->refs, 1, memory_order_relaxed);
}
#endif

static void osfs_root_release(keel_osfs_root_t* root) {
    if (!root || atomic_fetch_sub_explicit(&root->refs, 1, memory_order_acq_rel) != 1) return;
    if (root->handle != OSFS_BAD_HANDLE) osfs_close(root->handle);
#if defined(_WIN32)
    free(root->canonical);
#endif
    free(root);
}

keel_io_err_t keel_osfs_init(keel_osfs_t* fs, const char* root_path) {
    if (!fs) return KEEL_IO_OTHER;
    fs->root = NULL;
    if (!(keel_cap_current().mask & (KEEL_CAP_FS_READ | KEEL_CAP_FS_WRITE))) return KEEL_IO_PERMISSION_DENIED;
    if (!root_path || !*root_path) return KEEL_IO_INVALID_PATH;
    keel_osfs_root_t* root = calloc(1, sizeof(*root));
    if (!root) return KEEL_IO_OTHER;
    root->handle = OSFS_BAD_HANDLE;
    atomic_init(&root->refs, 1);
    fs->root = root;
    keel_io_err_t result = osfs_configure_root(root, root_path);
    if (result != KEEL_IO_OK) keel_osfs_destroy(fs);
    return result;
}

void keel_osfs_destroy(keel_osfs_t* fs) {
    if (!fs || !fs->root) return;
    osfs_root_release(fs->root);
    fs->root = NULL;
}

typedef struct {
    keel_osfs_root_t* root;
    osfs_handle_t parent;
    char* storage;
    const char* leaf;
#if defined(_WIN32)
    osfs_handle_t* ancestors;
    size_t depth;
#endif
} osfs_walk_t;

static keel_io_err_t osfs_copy_path(keel_path_view_t path, osfs_walk_t* walk) {
    if (path.len == SIZE_MAX) return KEEL_IO_INVALID_PATH;
    keel_io_err_t result = keel_path_validate(path);
    if (result != KEEL_IO_OK) return result;
    walk->storage = malloc(path.len + 1);
    if (!walk->storage) return KEEL_IO_OTHER;

    size_t components = 0;
    char* dest = walk->storage;
    for (size_t start = 0; start < path.len;) {
        size_t end = start;
        while (end < path.len && path.ptr[end] != '/') {
            if (path.ptr[end] == '\\' || path.ptr[end] == ':') return KEEL_IO_INVALID_PATH;
            ++end;
        }
        size_t len = end - start;
        if (len && !(len == 1 && path.ptr[start] == '.')) {
#if defined(_WIN32)
            /* Avoid aliases from Win32 trailing-dot/space normalization. */
            if (path.ptr[end - 1] == '.' || path.ptr[end - 1] == ' ')
                return KEEL_IO_INVALID_PATH;
#endif
            if (components++) *dest++ = '/';
            memcpy(dest, path.ptr + start, len);
            dest += len;
        }
        start = end + 1;
    }
    *dest = '\0';
#if defined(_WIN32)
    if (components) {
        if (components > SIZE_MAX / sizeof(*walk->ancestors)) return KEEL_IO_OTHER;
        walk->ancestors = malloc(components * sizeof(*walk->ancestors));
        if (!walk->ancestors) return KEEL_IO_OTHER;
    }
#endif
    return KEEL_IO_OK;
}

static void osfs_walk_close(osfs_walk_t* walk) {
#if defined(_WIN32)
    while (walk->depth) osfs_close(walk->ancestors[--walk->depth]);
    free(walk->ancestors);
#else
    if (walk->root && walk->parent != walk->root->handle) osfs_close(walk->parent);
#endif
    free(walk->storage);
}

static keel_io_err_t osfs_walk_prepared(osfs_walk_t* walk, bool mkdir_all) {
    for (char* name = walk->storage; *name;) {
        char* slash = strchr(name, '/');
        if (!slash && !mkdir_all) {
            walk->leaf = name;
            return KEEL_IO_OK;
        }
        if (slash) *slash = '\0';
        osfs_handle_t child;
        keel_io_err_t result = osfs_open_dir(walk->root, walk->parent, name, walk->storage, &child);
        if (result == KEEL_IO_NOT_FOUND && mkdir_all) {
#if defined(__linux__)
            result = osfs_check_parent(walk->root, walk->parent, walk->storage, name);
            if (result != KEEL_IO_OK) return result;
#endif
            result = osfs_create_dir(walk->root, walk->parent, name);
            if (result == KEEL_IO_OK || result == KEEL_IO_WOULD_BLOCK)
                result = osfs_open_dir(walk->root, walk->parent, name, walk->storage, &child);
        }
        if (slash) *slash = '/';
        if (result != KEEL_IO_OK) return result;
#if defined(_WIN32)
        walk->ancestors[walk->depth++] = child;
#else
        if (walk->parent != walk->root->handle) osfs_close(walk->parent);
#endif
        walk->parent = child;
        if (!slash) break;
        name = slash + 1;
    }
    return mkdir_all ? KEEL_IO_OK : KEEL_IO_INVALID_PATH;
}

static keel_io_err_t osfs_walk(keel_osfs_t* fs, keel_path_view_t path, bool mkdir_all,
                              osfs_walk_t* walk) {
    if (!fs || !fs->root) return KEEL_IO_CLOSED;
    walk->root = fs->root;
    walk->parent = fs->root->handle;
    keel_io_err_t result = osfs_copy_path(path, walk);
    if (result != KEEL_IO_OK) return result;
    return osfs_walk_prepared(walk, mkdir_all);
}

static keel_io_err_t osfs_open_read(keel_osfs_t* fs, keel_path_view_t path, osfs_handle_t* file) {
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(fs, path, false, &walk);
    if (result == KEEL_IO_OK)
        result = osfs_open_file(walk.root, walk.parent, walk.leaf, walk.storage, false, false, file);
    osfs_walk_close(&walk);
    return result;
}

static bool osfs_valid_range(uint64_t offset, size_t len) {
    uint64_t max = INT64_MAX;
#if !defined(_WIN32)
    if (sizeof(off_t) < sizeof(int64_t)) max = INT32_MAX;
#endif
    return offset <= max && len <= max - offset;
}

/* Keep the count passed to native POSIX and Win32 transfers representable. */
#define OSFS_CHUNK_LIMIT ((size_t)1 << 30)

static keel_io_err_t osfs_read_into(osfs_handle_t file, uint64_t offset, uint8_t* data,
                                    size_t len, size_t* count) {
    while (*count < len) {
        size_t remain = len - *count;
        size_t n;
        keel_io_err_t result = osfs_read_chunk(file, offset + *count, data + *count,
            remain > OSFS_CHUNK_LIMIT ? OSFS_CHUNK_LIMIT : remain, &n);
        if (result != KEEL_IO_OK || !n) return result;
        *count += n;
    }
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_write_from(osfs_handle_t file, uint64_t offset, const uint8_t* data,
                                     size_t len, size_t* count) {
    while (*count < len) {
        size_t remain = len - *count;
        size_t n;
        keel_io_err_t result = osfs_write_chunk(file, offset + *count, data + *count,
            remain > OSFS_CHUNK_LIMIT ? OSFS_CHUNK_LIMIT : remain, &n);
        if (result != KEEL_IO_OK) return result;
        if (!n) return KEEL_IO_OTHER;
        *count += n;
    }
    return KEEL_IO_OK;
}

keel_io_err_t keel_osfs_read_at(keel_osfs_t* fs, keel_path_view_t path, uint64_t offset,
                               uint8_t* data, size_t len, size_t* out_n) {
    if (out_n) *out_n = 0;
    if (!data && len) return KEEL_IO_OTHER;
    if (!osfs_valid_range(offset, len)) return KEEL_IO_LIMIT_EXCEEDED;
    osfs_handle_t file;
    keel_io_err_t result = osfs_open_read(fs, path, &file);
    if (result != KEEL_IO_OK) return result;
    size_t count = 0;
    result = osfs_read_into(file, offset, data, len, &count);
    osfs_close(file);
    if (out_n) *out_n = count;
    return result;
}

keel_io_err_t keel_osfs_write_at(keel_osfs_t* fs, keel_path_view_t path, uint64_t offset,
                                const uint8_t* data, size_t len, size_t* out_n) {
    if (out_n) *out_n = 0;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!data && len) return KEEL_IO_OTHER;
    if (!osfs_valid_range(offset, len)) return KEEL_IO_LIMIT_EXCEEDED;
    osfs_handle_t file;
    /* Keep the ancestor handles through the write, including the Windows
     * backend's protection against concurrent moves of an open directory. */
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(fs, path, false, &walk);
    if (result == KEEL_IO_OK)
        result = osfs_open_file(walk.root, walk.parent, walk.leaf, walk.storage, true, false, &file);
    size_t count = 0;
    if (result == KEEL_IO_OK) {
        result = osfs_write_from(file, offset, data, len, &count);
        osfs_close(file);
    }
    osfs_walk_close(&walk);
    if (out_n) *out_n = count;
    return result;
}

keel_io_err_t keel_osfs_mkdir_all(keel_osfs_t* fs, keel_path_view_t path) {
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(fs, path, true, &walk);
    osfs_walk_close(&walk);
    return result;
}

static keel_io_err_t osfs_remove_entry(keel_osfs_t* fs, keel_path_view_t path, bool allow_dir) {
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(fs, path, false, &walk);
    if (result == KEEL_IO_OK)
        result = osfs_target(walk.root, walk.parent, walk.storage, walk.leaf, allow_dir, true);
    osfs_walk_close(&walk);
    return result;
}

keel_io_err_t keel_osfs_remove(keel_osfs_t* fs, keel_path_view_t path) {
    return osfs_remove_entry(fs, path, true);
}

#if !defined(_WIN32)
static keel_io_err_t osfs_stat_posix(const struct stat* stat, keel_fs_stat_t* out) {
    if (S_ISLNK(stat->st_mode)) return KEEL_IO_PERMISSION_DENIED;
    if (S_ISREG(stat->st_mode)) out->kind = KEEL_FS_KIND_FILE;
    else if (S_ISDIR(stat->st_mode)) out->kind = KEEL_FS_KIND_DIRECTORY;
    else out->kind = KEEL_FS_KIND_OTHER;
    out->size = (int64_t)stat->st_size;
    out->mode = (int64_t)stat->st_mode;
#if defined(__APPLE__)
    struct timespec modified = stat->st_mtimespec;
#else
    struct timespec modified = stat->st_mtim;
#endif
    const int64_t ns_per_second = INT64_C(1000000000);
    if (modified.tv_sec < INT64_MIN / ns_per_second) out->mtime_ns = INT64_MIN;
    else if (modified.tv_sec > (INT64_MAX - modified.tv_nsec) / ns_per_second)
        out->mtime_ns = INT64_MAX;
    else out->mtime_ns = (int64_t)modified.tv_sec * ns_per_second + modified.tv_nsec;
    return KEEL_IO_OK;
}
#endif

static keel_io_err_t osfs_stat_handle(osfs_handle_t handle, keel_fs_stat_t* out) {
#if defined(_WIN32)
    bool is_dir;
    keel_io_err_t result = osfs_checked_type(handle, &is_dir);
    if (result != KEEL_IO_OK) return result;
    LARGE_INTEGER size;
    FILE_BASIC_INFO basic;
    if (!GetFileSizeEx(handle, &size) ||
        !GetFileInformationByHandleEx(handle, FileBasicInfo, &basic, sizeof(basic)))
        return osfs_error(GetLastError());
    out->kind = is_dir ? KEEL_FS_KIND_DIRECTORY : KEEL_FS_KIND_FILE;
    out->size = (int64_t)size.QuadPart;
    out->mode = 0;
    out->mtime_ns = (basic.LastWriteTime.QuadPart - INT64_C(116444736000000000)) * 100;
#else
    struct stat stat;
    if (fstat(handle, &stat) != 0) return osfs_error(errno);
    return osfs_stat_posix(&stat, out);
#endif
    return KEEL_IO_OK;
}

keel_io_err_t keel_osfs_stat(keel_osfs_t* fs, keel_path_view_t path, keel_fs_stat_t* out) {
    if (out) memset(out, 0, sizeof(*out));
    if (!out) return KEEL_IO_OTHER;
    if (!fs || !fs->root) return KEEL_IO_CLOSED;
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
    osfs_walk_t walk = {0};
    walk.root = fs->root;
    walk.parent = fs->root->handle;
    keel_io_err_t result = osfs_copy_path(path, &walk);
    if (result != KEEL_IO_OK) {
        osfs_walk_close(&walk);
        return result;
    }
    if (walk.storage[0] == '\0') {
        result = osfs_stat_handle(fs->root->handle, out);
        osfs_walk_close(&walk);
        return result;
    }
    result = osfs_walk_prepared(&walk, false);
    if (result != KEEL_IO_OK) {
        osfs_walk_close(&walk);
        return result;
    }
#if defined(_WIN32)
    osfs_handle_t handle;
    bool is_dir;
    result = osfs_nt_child(walk.root, walk.parent, walk.leaf, FILE_READ_ATTRIBUTES,
                           FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           OSFS_NT_OPEN, OSFS_NT_OPEN_REPARSE, &handle, &is_dir);
    if (result == KEEL_IO_OK) {
        result = osfs_stat_handle(handle, out);
        osfs_close(handle);
    }
#else
    struct stat stat;
#if defined(__linux__)
    int fd = osfs_open_beneath(walk.root->handle, walk.storage, O_PATH | O_NOFOLLOW | O_CLOEXEC, 0);
    if (fd >= 0) {
        result = osfs_stat_handle(fd, out);
        osfs_close(fd);
        osfs_walk_close(&walk);
        return result;
    }
    if (errno != ENOSYS) {
        result = osfs_error(errno);
        osfs_walk_close(&walk);
        return result;
    }
#endif
    result = osfs_check_parent(walk.root, walk.parent, walk.storage, walk.leaf);
    if (result == KEEL_IO_OK) {
        if (fstatat(walk.parent, walk.leaf, &stat, AT_SYMLINK_NOFOLLOW) != 0)
            result = osfs_error(errno);
        else
            result = osfs_stat_posix(&stat, out);
    }
#endif
    osfs_walk_close(&walk);
    return result;
}

keel_io_err_t keel_osfs_open_dir(keel_osfs_t* fs, keel_path_view_t path, keel_osfs_t* out) {
    if (!out) return KEEL_IO_OTHER;
    out->root = NULL;
    if (!fs || !fs->root) return KEEL_IO_CLOSED;
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
    osfs_walk_t walk = {0};
    walk.root = fs->root;
    walk.parent = fs->root->handle;
    keel_io_err_t result = osfs_copy_path(path, &walk);
    if (result != KEEL_IO_OK) {
        osfs_walk_close(&walk);
        return result;
    }
    osfs_handle_t child = OSFS_BAD_HANDLE;
    if (walk.storage[0] == '\0') {
        child = osfs_reopen_directory(fs->root->handle);
        if (child == OSFS_BAD_HANDLE) {
#if defined(_WIN32)
            result = osfs_error(GetLastError());
#else
            result = osfs_error(errno);
#endif
        }
    } else {
        result = osfs_walk_prepared(&walk, false);
        if (result == KEEL_IO_OK)
            result = osfs_open_dir(walk.root, walk.parent, walk.leaf, walk.storage, &child);
    }
    osfs_walk_close(&walk);
    if (result != KEEL_IO_OK) return result;
    keel_osfs_root_t* root = calloc(1, sizeof(*root));
    if (!root) {
        osfs_close(child);
        return KEEL_IO_OTHER;
    }
    result = osfs_root_adopt(root, fs->root, child);
    if (result != KEEL_IO_OK) {
        osfs_close(child);
        free(root);
        return result;
    }
    out->root = root;
    return KEEL_IO_OK;
}

enum {
    OSFS_TEMP_DIR_CAPACITY = sizeof(".keel-") + 16,
    OSFS_TEMP_FILE_CAPACITY = sizeof(".keel-") + 32,
    OSFS_TEMP_ATTEMPTS = 16
};

static bool osfs_temp_name(char* name, size_t capacity) {
    uint64_t first;
    if (!osfs_entropy(&first)) return false;
    if (capacity == OSFS_TEMP_FILE_CAPACITY) {
        uint64_t second;
        if (!osfs_entropy(&second)) return false;
        snprintf(name, capacity, ".keel-%016llx%016llx",
                 (unsigned long long)first, (unsigned long long)second);
    } else {
        snprintf(name, capacity, ".keel-%016llx", (unsigned long long)first);
    }
    return true;
}

keel_io_err_t keel_osfs_temp_dir(keel_osfs_t* fs, char* out_path, size_t capacity) {
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!fs || !fs->root) return KEEL_IO_CLOSED;
    if (!out_path || capacity < OSFS_TEMP_DIR_CAPACITY) return KEEL_IO_LIMIT_EXCEEDED;
    char name[OSFS_TEMP_DIR_CAPACITY];
    for (int attempt = 0; attempt < OSFS_TEMP_ATTEMPTS; ++attempt) {
        if (!osfs_temp_name(name, sizeof(name))) return KEEL_IO_OTHER;
        keel_io_err_t result = osfs_create_dir(fs->root, fs->root->handle, name);
        if (result == KEEL_IO_WOULD_BLOCK) continue;
        if (result == KEEL_IO_OK) memcpy(out_path, name, sizeof(name));
        return result;
    }
    return KEEL_IO_WOULD_BLOCK;
}

#if !defined(_WIN32)
enum { OSFS_WALK_IGNORE_BYTES = 1024 * 1024 };

typedef struct {
    char* pattern;
    bool negated;
    bool dir_only;
    bool anchored;
    bool has_slash;
} osfs_walk_rule_t;

typedef struct {
    osfs_handle_t fd;
    char* rel;
    int64_t depth;
    DIR* stream;
    osfs_walk_rule_t* rules;
    size_t rule_count;
} osfs_walk_frame_t;

struct keel_osfs_walk {
    keel_osfs_root_t* root;
    osfs_walk_frame_t* frames;
    size_t depth;
    size_t capacity;
    int64_t max_depth;
    bool gitignore;
    char* current_path;
    int64_t current_kind;
    int64_t current_depth;
};

static char* osfs_strdup(const char* text) {
    size_t length = strlen(text);
    char* copy = malloc(length + 1);
    if (copy) memcpy(copy, text, length + 1);
    return copy;
}

/* Match one component at a time. A component consisting of ** can retry at
 * each following directory boundary. */
static bool osfs_walk_glob(char* pattern, char* text) {
    char* retry_pattern = NULL;
    char* retry_text = NULL;
    while (true) {
        char* pattern_end = strchr(pattern, '/');
        char* text_end = strchr(text, '/');
        if (pattern_end && pattern_end - pattern == 2 && memcmp(pattern, "**", 2) == 0) {
            retry_pattern = pattern = pattern_end + 1;
            retry_text = text;
            continue;
        }
        if (!pattern_end && strcmp(pattern, "**") == 0) return true;

        if (pattern_end) *pattern_end = '\0';
        if (text_end) *text_end = '\0';
        bool matches = fnmatch(pattern, text, 0) == 0;
        if (pattern_end) *pattern_end = '/';
        if (text_end) *text_end = '/';

        if (matches && !pattern_end && !text_end) return true;
        if (matches && pattern_end && text_end) {
            pattern = pattern_end + 1;
            text = text_end + 1;
        } else {
            char* slash = retry_text ? strchr(retry_text, '/') : NULL;
            if (!slash) return false;
            retry_text = text = slash + 1;
            pattern = retry_pattern;
        }
    }
}

static void osfs_walk_rules_destroy(osfs_walk_rule_t* rules, size_t count) {
    for (size_t i = 0; i < count; ++i) free(rules[i].pattern);
    free(rules);
}

static bool osfs_walk_add_rule(osfs_walk_frame_t* frame, const char* line) {
    size_t length = strlen(line);
    if (length && line[length - 1] == '\r') --length;
    while (length && line[length - 1] == ' ') {
        size_t at = length - 1;
        while (at && line[at - 1] == '\\') --at;
        if ((length - 1 - at) % 2) break;
        --length;
    }
    if (length == 0 || line[0] == '#') return true;
    bool negated = false;
    if (line[0] == '!') {
        negated = true;
        ++line;
        --length;
    }
    bool anchored = false;
    if (length && line[0] == '/') {
        anchored = true;
        ++line;
        --length;
    }
    bool dir_only = false;
    if (length && line[length - 1] == '/') {
        dir_only = true;
        --length;
    }
    if (!length) return true;
    char* pattern = malloc(length + 1);
    if (!pattern) return false;
    memcpy(pattern, line, length);
    pattern[length] = '\0';
    bool has_slash = strchr(pattern, '/') != NULL;
    osfs_walk_rule_t* grown = realloc(frame->rules, (frame->rule_count + 1) * sizeof(*grown));
    if (!grown) {
        free(pattern);
        return false;
    }
    frame->rules = grown;
    frame->rules[frame->rule_count++] = (osfs_walk_rule_t){
        .pattern = pattern,
        .negated = negated,
        .dir_only = dir_only,
        .anchored = anchored,
        .has_slash = has_slash,
    };
    return true;
}

static bool osfs_walk_load_ignore(osfs_walk_frame_t* frame) {
    int file;
    do {
        file = openat(frame->fd, ".gitignore", O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
    } while (file < 0 && errno == EINTR);
    if (file < 0) return true;
    struct stat stat;
    if (fstat(file, &stat) != 0 || !S_ISREG(stat.st_mode) || stat.st_size < 0 ||
        (uint64_t)stat.st_size > OSFS_WALK_IGNORE_BYTES) {
        close(file);
        return true;
    }
    size_t capacity = (size_t)stat.st_size + 1;
    char* text = malloc(capacity);
    if (!text) {
        close(file);
        return false;
    }
    size_t used = 0;
    while (used < capacity - 1) {
        ssize_t count = read(file, text + used, capacity - 1 - used);
        if (count < 0 && errno == EINTR) continue;
        if (count < 0) {
            free(text);
            close(file);
            return true;
        }
        if (!count) break;
        used += (size_t)count;
    }
    close(file);
    text[used] = '\0';
    bool ok = true;
    char* line = text;
    while (line && ok) {
        char* end = strchr(line, '\n');
        if (end) *end = '\0';
        ok = osfs_walk_add_rule(frame, line);
        line = end ? end + 1 : NULL;
    }
    free(text);
    return ok;
}

static void osfs_walk_frame_destroy(osfs_walk_frame_t* frame) {
    closedir(frame->stream);
    osfs_walk_rules_destroy(frame->rules, frame->rule_count);
    free(frame->rel);
}

/* Takes ownership of fd and rel, including on failure. */
static keel_io_err_t osfs_walk_push(keel_osfs_walk_t* walk, osfs_handle_t fd, char* rel,
                                    int64_t depth) {
    if (walk->depth == walk->capacity) {
        size_t next = walk->capacity ? walk->capacity * 2 : 8;
        osfs_walk_frame_t* grown = realloc(walk->frames, next * sizeof(*grown));
        if (!grown) {
            osfs_close(fd);
            free(rel);
            return KEEL_IO_OTHER;
        }
        walk->frames = grown;
        walk->capacity = next;
    }
    DIR* stream = fdopendir(fd);
    if (!stream) {
        int error = errno;
        osfs_close(fd);
        free(rel);
        return osfs_error(error);
    }
    osfs_walk_frame_t frame = {.fd = fd, .stream = stream, .rel = rel, .depth = depth};
    if (walk->gitignore && !osfs_walk_load_ignore(&frame)) {
        osfs_walk_frame_destroy(&frame);
        return KEEL_IO_OTHER;
    }
    walk->frames[walk->depth++] = frame;
    return KEEL_IO_OK;
}

static bool osfs_walk_ignored(const keel_osfs_walk_t* walk, char* path,
                              char* name, bool is_dir) {
    bool ignored = false;
    for (size_t i = 0; i < walk->depth; ++i) {
        const osfs_walk_frame_t* frame = &walk->frames[i];
        size_t base_length = strlen(frame->rel);
        char* relative = path;
        if (base_length) {
            if (strncmp(path, frame->rel, base_length) != 0 || path[base_length] != '/')
                continue;
            relative = path + base_length + 1;
        }
        for (size_t j = 0; j < frame->rule_count; ++j) {
            const osfs_walk_rule_t* rule = &frame->rules[j];
            if (rule->dir_only && !is_dir) continue;
            char* target = (rule->has_slash || rule->anchored) ? relative : name;
            if (osfs_walk_glob(rule->pattern, target)) ignored = !rule->negated;
        }
    }
    return ignored;
}

keel_io_err_t keel_osfs_walk_create(keel_osfs_t* fs, keel_path_view_t root, int64_t max_depth,
                                    bool gitignore, keel_osfs_walk_t** out) {
    if (out) *out = NULL;
    if (!out) return KEEL_IO_OTHER;
    if (!fs || !fs->root) return KEEL_IO_CLOSED;
    if (max_depth < 0) return KEEL_IO_INVALID_PATH;
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
    keel_osfs_walk_t* walk = calloc(1, sizeof(*walk));
    if (!walk) return KEEL_IO_OTHER;
    walk->max_depth = max_depth;
    walk->gitignore = gitignore;
    osfs_root_retain(fs->root);
    walk->root = fs->root;

    osfs_walk_t prepared = {.root = fs->root, .parent = fs->root->handle};
    keel_io_err_t result = osfs_copy_path(root, &prepared);
    osfs_handle_t fd = OSFS_BAD_HANDLE;
    if (result == KEEL_IO_OK && prepared.storage[0] == '\0') {
        fd = osfs_reopen_directory(fs->root->handle);
        if (fd == OSFS_BAD_HANDLE) result = osfs_error(errno);
    } else if (result == KEEL_IO_OK) {
        result = osfs_walk_prepared(&prepared, false);
        if (result == KEEL_IO_OK)
            result = osfs_open_dir(prepared.root, prepared.parent, prepared.leaf,
                                   prepared.storage, &fd);
    }
    char* rel = prepared.storage;
    prepared.storage = NULL;
    osfs_walk_close(&prepared);
    if (result != KEEL_IO_OK) {
        if (fd != OSFS_BAD_HANDLE) osfs_close(fd);
        free(rel);
        keel_osfs_walk_destroy(walk);
        return result;
    }
    result = osfs_walk_push(walk, fd, rel, 0);
    if (result != KEEL_IO_OK) {
        keel_osfs_walk_destroy(walk);
        return result;
    }
    *out = walk;
    return KEEL_IO_OK;
}

static keel_io_err_t osfs_walk_entry_kind(osfs_handle_t parent, const char* name,
                                          int64_t* kind) {
    struct stat stat;
    if (fstatat(parent, name, &stat, AT_SYMLINK_NOFOLLOW) != 0) return osfs_error(errno);
    if (S_ISLNK(stat.st_mode)) {
        *kind = 0;
        return KEEL_IO_OK;
    }
    if (S_ISREG(stat.st_mode)) *kind = KEEL_FS_KIND_FILE;
    else if (S_ISDIR(stat.st_mode)) *kind = KEEL_FS_KIND_DIRECTORY;
    else *kind = KEEL_FS_KIND_OTHER;
    return KEEL_IO_OK;
}

static char* osfs_walk_join(const char* directory, const char* name) {
    size_t directory_length = strlen(directory);
    size_t name_length = strlen(name);
    if (directory_length > SIZE_MAX - name_length - 2) return NULL;
    char* path = malloc(directory_length + name_length + 2);
    if (!path) return NULL;
    if (directory_length) {
        memcpy(path, directory, directory_length);
        path[directory_length] = '/';
        memcpy(path + directory_length + 1, name, name_length + 1);
    } else {
        memcpy(path, name, name_length + 1);
    }
    return path;
}

int32_t keel_osfs_walk_next(keel_osfs_walk_t* walk) {
    if (!walk) return -KEEL_IO_CLOSED;
    free(walk->current_path);
    walk->current_path = NULL;
    while (walk->depth) {
        osfs_walk_frame_t* frame = &walk->frames[walk->depth - 1];
        errno = 0;
        struct dirent* entry = frame->depth < walk->max_depth ? readdir(frame->stream) : NULL;
        if (!entry) {
            if (errno) return -(int32_t)osfs_error(errno);
            osfs_walk_frame_destroy(frame);
            --walk->depth;
            continue;
        }
        const char* name = entry->d_name;
        if (!strcmp(name, ".") || !strcmp(name, "..")) continue;
        char* path = osfs_walk_join(frame->rel, name);
        if (!path) return -KEEL_IO_OTHER;
        char* leaf = path + (frame->rel[0] ? strlen(frame->rel) + 1 : 0);
        keel_io_err_t result = KEEL_IO_OK;
        if (frame->rel[0])
            result = osfs_check_parent(walk->root, frame->fd, path, leaf);
        int64_t kind = 0;
        if (result == KEEL_IO_OK)
            result = osfs_walk_entry_kind(frame->fd, leaf, &kind);
        if (result != KEEL_IO_OK || kind == 0) {
            free(path);
            if (result == KEEL_IO_OK || result == KEEL_IO_NOT_FOUND) continue;
            return -(int32_t)result;
        }
        bool is_dir = kind == KEEL_FS_KIND_DIRECTORY;
        if (walk->gitignore && osfs_walk_ignored(walk, path, leaf, is_dir)) {
            free(path);
            continue;
        }
        int64_t depth = frame->depth + 1;
        if (is_dir && depth < walk->max_depth) {
            osfs_handle_t child;
            result = osfs_open_dir(walk->root, frame->fd, leaf, path, &child);
            if (result != KEEL_IO_OK) {
                free(path);
                if (result == KEEL_IO_NOT_FOUND || result == KEEL_IO_INVALID_PATH) continue;
                return -(int32_t)result;
            }
            char* child_rel = osfs_strdup(path);
            if (!child_rel) {
                osfs_close(child);
                free(path);
                return -KEEL_IO_OTHER;
            }
            result = osfs_walk_push(walk, child, child_rel, depth);
            if (result != KEEL_IO_OK) {
                free(path);
                return -(int32_t)result;
            }
        }
        walk->current_path = path;
        walk->current_kind = kind;
        walk->current_depth = depth;
        return 1;
    }
    return 0;
}

const char* keel_osfs_walk_path(const keel_osfs_walk_t* walk) {
    return walk && walk->current_path ? walk->current_path : "";
}

int64_t keel_osfs_walk_kind(const keel_osfs_walk_t* walk) {
    return walk ? walk->current_kind : 0;
}

int64_t keel_osfs_walk_depth(const keel_osfs_walk_t* walk) {
    return walk ? walk->current_depth : 0;
}

void keel_osfs_walk_destroy(keel_osfs_walk_t* walk) {
    if (!walk) return;
    while (walk->depth) {
        --walk->depth;
        osfs_walk_frame_destroy(&walk->frames[walk->depth]);
    }
    free(walk->frames);
    free(walk->current_path);
    if (walk->root) osfs_root_release(walk->root);
    free(walk);
}
#else
struct keel_osfs_walk {
    int unused;
};

keel_io_err_t keel_osfs_walk_create(keel_osfs_t* fs, keel_path_view_t root, int64_t max_depth,
                                    bool gitignore, keel_osfs_walk_t** out) {
    (void)fs;
    (void)root;
    (void)max_depth;
    (void)gitignore;
    if (out) *out = NULL;
    return KEEL_IO_OTHER;
}

int32_t keel_osfs_walk_next(keel_osfs_walk_t* walk) {
    (void)walk;
    return -KEEL_IO_OTHER;
}

const char* keel_osfs_walk_path(const keel_osfs_walk_t* walk) {
    (void)walk;
    return "";
}

int64_t keel_osfs_walk_kind(const keel_osfs_walk_t* walk) {
    (void)walk;
    return 0;
}

int64_t keel_osfs_walk_depth(const keel_osfs_walk_t* walk) {
    (void)walk;
    return 0;
}

void keel_osfs_walk_destroy(keel_osfs_walk_t* walk) {
    free(walk);
}
#endif

/* 0 = missing, 1 = regular file, 2 = directory. Symlinks are rejected. */
static keel_io_err_t osfs_entry_kind(keel_osfs_root_t* root, osfs_handle_t parent,
                                     char* relative, const char* name, int* kind) {
#if defined(_WIN32)
    (void)relative;
    osfs_handle_t handle;
    bool is_dir;
    keel_io_err_t result = osfs_nt_child(root, parent, name, FILE_READ_ATTRIBUTES,
                                       FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                       OSFS_NT_OPEN, OSFS_NT_OPEN_REPARSE, &handle, &is_dir);
    if (result != KEEL_IO_OK) return result;
    osfs_close(handle);
    *kind = is_dir ? 2 : 1;
    return KEEL_IO_OK;
#else
    keel_io_err_t result = osfs_check_parent(root, parent, relative, name);
    if (result != KEEL_IO_OK) return result;
    struct stat stat;
    if (fstatat(parent, name, &stat, AT_SYMLINK_NOFOLLOW) != 0) return osfs_error(errno);
    if (S_ISLNK(stat.st_mode)) return KEEL_IO_PERMISSION_DENIED;
    if (S_ISDIR(stat.st_mode)) *kind = 2;
    else if (S_ISREG(stat.st_mode)) *kind = 1;
    else *kind = 0;
    return KEEL_IO_OK;
#endif
}

static keel_io_err_t osfs_kind(keel_osfs_t* fs, keel_path_view_t path, int* kind) {
    *kind = 0;
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return KEEL_IO_PERMISSION_DENIED;
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(fs, path, false, &walk);
    if (result == KEEL_IO_OK)
        result = osfs_entry_kind(walk.root, walk.parent, walk.storage, walk.leaf, kind);
    osfs_walk_close(&walk);
    if (result == KEEL_IO_NOT_FOUND) result = KEEL_IO_OK;
    return result;
}

int64_t keel_fs_os_exists(int64_t fs, const char* path) {
    if (!fs || !path) return 0;
    int kind;
    keel_path_view_t view = {.ptr = path, .len = strlen(path)};
    return osfs_kind((keel_osfs_t*)(intptr_t)fs, view, &kind) == KEEL_IO_OK && kind != 0;
}

int64_t keel_fs_os_is_dir(int64_t fs, const char* path) {
    if (!fs || !path) return 0;
    int kind;
    keel_path_view_t view = {.ptr = path, .len = strlen(path)};
    return osfs_kind((keel_osfs_t*)(intptr_t)fs, view, &kind) == KEEL_IO_OK && kind == 2;
}

int64_t keel_fs_os_is_file(int64_t fs, const char* path) {
    if (!fs || !path) return 0;
    int kind;
    keel_path_view_t view = {.ptr = path, .len = strlen(path)};
    return osfs_kind((keel_osfs_t*)(intptr_t)fs, view, &kind) == KEEL_IO_OK && kind == 1;
}

int64_t keel_fs_os_rename(int64_t fs, const char* from, const char* to) {
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!fs || !from || !to) return KEEL_IO_OTHER;
    keel_osfs_t* handle = (keel_osfs_t*)(intptr_t)fs;
    keel_path_view_t source = {.ptr = from, .len = strlen(from)};
    keel_path_view_t target = {.ptr = to, .len = strlen(to)};
    osfs_walk_t source_walk = {0}, target_walk = {0};
    keel_io_err_t result = osfs_walk(handle, source, false, &source_walk);
    if (result == KEEL_IO_OK) result = osfs_walk(handle, target, false, &target_walk);
    if (result == KEEL_IO_OK) {
#if defined(_WIN32)
        osfs_handle_t file;
        bool is_dir;
        result = osfs_nt_child(source_walk.root, source_walk.parent, source_walk.leaf, DELETE,
                              FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              OSFS_NT_OPEN, OSFS_NT_OPEN_REPARSE, &file, &is_dir);
        if (result == KEEL_IO_OK) {
            result = osfs_replace(source_walk.root, file, target_walk.parent, NULL, NULL,
                                  target_walk.leaf);
            osfs_close(file);
        }
#else
        result = osfs_check_parent(source_walk.root, source_walk.parent, source_walk.storage,
                                   source_walk.leaf);
        if (result == KEEL_IO_OK)
            result = osfs_check_parent(target_walk.root, target_walk.parent, target_walk.storage,
                                       target_walk.leaf);
        if (result == KEEL_IO_OK &&
            renameat(source_walk.parent, source_walk.leaf, target_walk.parent, target_walk.leaf) != 0)
            result = osfs_error(errno);
#endif
    }
    osfs_walk_close(&source_walk);
    osfs_walk_close(&target_walk);
    return result;
}

#if !defined(_WIN32)
static int osfs_name_compare(const void* left, const void* right) {
    return strcmp(*(const char* const*)left, *(const char* const*)right);
}
#endif

const char* keel_fs_os_read_dir(int64_t fs, const char* path) {
    if (!keel_cap_require(KEEL_CAP_FS_READ) || !fs || !path) return "";
#if defined(_WIN32)
    (void)path;
    return "";
#else
    keel_path_view_t view = {.ptr = path, .len = strlen(path)};
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk((keel_osfs_t*)(intptr_t)fs, view, false, &walk);
    if (result != KEEL_IO_OK) {
        osfs_walk_close(&walk);
        return "";
    }
    osfs_handle_t dir;
    result = osfs_open_dir(walk.root, walk.parent, walk.leaf, walk.storage, &dir);
    osfs_walk_close(&walk);
    if (result != KEEL_IO_OK) return "";
    DIR* stream = fdopendir(dir);
    if (!stream) {
        osfs_close(dir);
        return "";
    }
    char** names = NULL;
    size_t count = 0, capacity = 0, total = 0;
    for (;;) {
        struct dirent* entry = readdir(stream);
        if (!entry) break;
        if (!strcmp(entry->d_name, ".") || !strcmp(entry->d_name, "..")) continue;
        size_t len = strlen(entry->d_name);
        if (count == capacity) {
            size_t next = capacity ? capacity * 2 : 16;
            char** grown = realloc(names, next * sizeof(*grown));
            if (!grown) break;
            names = grown;
            capacity = next;
        }
        names[count] = malloc(len + 1);
        if (!names[count]) break;
        memcpy(names[count], entry->d_name, len + 1);
        ++count;
        total += len + 1;
    }
    closedir(stream);
    if (count) qsort(names, count, sizeof(*names), osfs_name_compare);
    char* out = keel_rt_alloc_cstr(total);
    if (out) {
        char* dest = out;
        for (size_t i = 0; i < count; ++i) {
            size_t len = strlen(names[i]);
            memcpy(dest, names[i], len);
            dest += len;
            *dest++ = '\n';
        }
        *dest = '\0';
    }
    for (size_t i = 0; i < count; ++i) free(names[i]);
    free(names);
    return out ? out : "";
#endif
}

static keel_io_err_t osfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* data,
                                       size_t max, size_t* out_n) {
    if (out_n) *out_n = 0;
    osfs_handle_t file;
    keel_io_err_t result = osfs_open_read(ctx, path, &file);
    if (result != KEEL_IO_OK) return result;
    uint64_t size;
    size_t count = 0;
    result = osfs_file_size(file, &size);
    if (result == KEEL_IO_OK) {
        if (size > max || (data && !osfs_valid_range(0, max))) {
            result = KEEL_IO_LIMIT_EXCEEDED;
        } else if (!data) {
            count = (size_t)size;
        } else {
            result = osfs_read_into(file, 0, data, max, &count);
            if (result == KEEL_IO_OK && count == max) {
                uint8_t byte;
                size_t extra;
                result = osfs_read_chunk(file, max, &byte, 1, &extra);
                if (result == KEEL_IO_OK && extra) result = KEEL_IO_LIMIT_EXCEEDED;
            }
        }
    }
    osfs_close(file);
    if (out_n) *out_n = count;
    return result;
}

static keel_io_err_t osfs_write_atomic(void* ctx, bool read_only, keel_path_view_t path,
                                       const uint8_t* data, size_t len) {
    if (read_only) return KEEL_IO_READ_ONLY;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!data && len) return KEEL_IO_OTHER;
    if (!osfs_valid_range(0, len)) return KEEL_IO_LIMIT_EXCEEDED;
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(ctx, path, false, &walk);
    if (result == KEEL_IO_OK) {
        result = osfs_target(walk.root, walk.parent, walk.storage, walk.leaf, false, false);
        if (result == KEEL_IO_NOT_FOUND) result = KEEL_IO_OK;
    }
    if (result != KEEL_IO_OK) {
        osfs_walk_close(&walk);
        return result;
    }
    osfs_handle_t file;
    char name[OSFS_TEMP_FILE_CAPACITY];
    for (int attempt = 0; attempt < OSFS_TEMP_ATTEMPTS; ++attempt) {
        if (!osfs_temp_name(name, sizeof(name))) {
            result = KEEL_IO_OTHER;
            break;
        }
        if (!strcmp(name, walk.leaf)) {
            result = KEEL_IO_WOULD_BLOCK;
            continue;
        }
#if defined(__linux__)
        result = osfs_check_parent(walk.root, walk.parent, walk.storage, walk.leaf);
        if (result != KEEL_IO_OK) break;
#endif
        result = osfs_open_file(walk.root, walk.parent, name, NULL, true, true, &file);
        if (result != KEEL_IO_WOULD_BLOCK) break;
    }
    if (result == KEEL_IO_OK) {
        size_t count = 0;
        result = osfs_write_from(file, 0, data, len, &count);
        if (result == KEEL_IO_OK) result = osfs_flush(file);
        if (result == KEEL_IO_OK)
            result = osfs_replace(walk.root, file, walk.parent, name, walk.storage, walk.leaf);
        if (result != KEEL_IO_OK) {
            keel_io_err_t discard = osfs_discard_temp(walk.root, file, walk.parent, name,
                                                       walk.storage, walk.leaf);
            if (discard == KEEL_IO_PERMISSION_DENIED) result = discard;
        }
        osfs_close(file);
    }
    osfs_walk_close(&walk);
    return result;
}

static keel_io_err_t osfs_remove_file(void* ctx, bool read_only, keel_path_view_t path) {
    return read_only ? KEEL_IO_READ_ONLY : osfs_remove_entry(ctx, path, false);
}

keel_fs_t keel_osfs_as_fs(keel_osfs_t* fs) {
    return (keel_fs_t){fs, false, osfs_read_bounded, osfs_write_atomic, osfs_remove_file};
}
