#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_types.h"
#include "keel/runtime/rt_collections.h"
#include "rt_crc32.h"

#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <windows.h>
#include <winternl.h>
#include <wchar.h>
#else
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <time.h>
#include <unistd.h>
#if defined(__linux__)
#if defined(__has_include) && __has_include(<linux/openat2.h>)
#include <linux/openat2.h>
#else
struct open_how {
    uint64_t flags;
    uint64_t mode;
    uint64_t resolve;
};
#define RESOLVE_NO_SYMLINKS 0x04ULL
#define RESOLVE_BENEATH     0x08ULL
#define RESOLVE_NO_XDEV     0x01ULL
#endif
#include <sys/random.h>
#include <sys/syscall.h>
#ifndef SYS_openat2
#define SYS_openat2 437
#endif
#elif defined(__APPLE__)
#include <pthread.h>
#include <sys/clonefile.h>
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
    if (memchr(pv.ptr, '\0', pv.len)) return KEEL_IO_INVALID_PATH;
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

static keel_io_err_t fs_validate_read(keel_path_view_t path) {
    return keel_cap_require(KEEL_CAP_FS_READ) ? keel_path_validate(path) : KEEL_IO_PERMISSION_DENIED;
}

static keel_io_err_t fs_validate_write(keel_path_view_t path, bool read_only) {
    if (read_only) return KEEL_IO_READ_ONLY;
    return keel_cap_require(KEEL_CAP_FS_WRITE) ? keel_path_validate(path) : KEEL_IO_PERMISSION_DENIED;
}

static bool fs_path_matches(keel_path_view_t path, const char* name) {
    return strlen(name) == path.len && memcmp(name, path.ptr, path.len) == 0;
}

static keel_io_err_t fs_read_bytes(const uint8_t* data, size_t len, uint8_t* out,
                                   size_t max_bytes, size_t* out_len) {
    if (len > max_bytes) return KEEL_IO_LIMIT_EXCEEDED;
    if (out && len) memcpy(out, data, len);
    if (out_len) *out_len = len;
    return KEEL_IO_OK;
}

static keel_memfs_entry_t* memfs_find(keel_memfs_t* mfs, keel_path_view_t path, bool create) {
    keel_memfs_entry_t* free_slot = NULL;
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        keel_memfs_entry_t* entry = &mfs->files[i];
        if (entry->used) {
            if (fs_path_matches(path, entry->path)) return entry;
        } else if (!free_slot) {
            free_slot = entry;
        }
    }
    return create ? free_slot : NULL;
}

static keel_io_err_t memfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t result = fs_validate_read(path);
    if (result != KEEL_IO_OK) return result;
    const keel_memfs_entry_t* entry = memfs_find(ctx, path, false);
    if (!entry) return KEEL_IO_NOT_FOUND;
    return fs_read_bytes(entry->data, entry->len, out_buf, max_bytes, out_len);
}

static keel_io_err_t memfs_write_atomic(void* ctx, bool read_only, keel_path_view_t path, const uint8_t* data, size_t len) {
    keel_io_err_t result = fs_validate_write(path, read_only);
    if (result != KEEL_IO_OK) return result;
    keel_memfs_t* mfs = ctx;
    if (path.len >= sizeof(mfs->files[0].path)) return KEEL_IO_INVALID_PATH;
    keel_memfs_entry_t* slot = memfs_find(mfs, path, true);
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
    keel_io_err_t result = fs_validate_write(path, read_only);
    if (result != KEEL_IO_OK) return result;
    keel_memfs_entry_t* entry = memfs_find(ctx, path, false);
    if (!entry) return KEEL_IO_NOT_FOUND;
    free(entry->data);
    entry->data = NULL;
    entry->used = false;
    return KEEL_IO_OK;
}

keel_fs_t keel_memfs_as_fs(keel_memfs_t* mfs) {
    return (keel_fs_t){mfs, false, memfs_read_bounded, memfs_write_atomic, memfs_remove_file};
}

static keel_io_err_t embedfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t result = fs_validate_read(path);
    if (result != KEEL_IO_OK) return result;
    const keel_embedfs_t* efs = (const keel_embedfs_t*)ctx;
    for (size_t i = 0; i < efs->count; ++i) {
        const keel_embed_entry_t* entry = &efs->entries[i];
        if (fs_path_matches(path, entry->path))
            return fs_read_bytes(entry->data, entry->len, out_buf, max_bytes, out_len);
    }
    return KEEL_IO_NOT_FOUND;
}

keel_fs_t keel_embedfs_as_fs(const keel_embedfs_t* efs) {
    return (keel_fs_t){(void*)efs, true, embedfs_read_bounded, fs_write_read_only, fs_remove_read_only};
}

static keel_io_err_t simfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t result = fs_validate_read(path);
    if (result != KEEL_IO_OK) return result;
    keel_simfs_t* sfs = (keel_simfs_t*)ctx;
    if (path.len >= sizeof(sfs->storage->files[0].name)) return KEEL_IO_INVALID_PATH;
    for (size_t i = 0; i < sfs->storage->file_count; ++i) {
        if ((sfs->storage->files[i].exists_durable || sfs->storage->files[i].exists_pending) &&
            fs_path_matches(path, sfs->storage->files[i].name)) {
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
    keel_io_err_t result = fs_validate_write(path, read_only);
    if (result != KEEL_IO_OK) return result;
    keel_simfs_t* sfs = (keel_simfs_t*)ctx;
    char name[sizeof(sfs->storage->files[0].name)] = {0};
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
    return fs_validate_write(path, read_only);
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
    keel_io_err_t result = fs_validate_read(path);
    if (result != KEEL_IO_OK) return result;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.read_bounded(target.ctx, rel, out_buf, max_bytes, out_len);
}

static keel_io_err_t mountfs_write(void* ctx, bool ro, keel_path_view_t path, const uint8_t* data, size_t len) {
    keel_io_err_t result = fs_validate_write(path, ro);
    if (result != KEEL_IO_OK) return result;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.write_atomic(target.ctx, target.read_only, rel, data, len);
}

static keel_io_err_t mountfs_remove(void* ctx, bool ro, keel_path_view_t path) {
    keel_io_err_t result = fs_validate_write(path, ro);
    if (result != KEEL_IO_OK) return result;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.remove_file(target.ctx, target.read_only, rel);
}

keel_fs_t keel_mountfs_as_fs(keel_mountfs_t* m) {
    return (keel_fs_t){m, false, mountfs_read, mountfs_write, mountfs_remove};
}

/* OsFs resolves by directory capability. Each backend rejects links before
 * opening data or descending, and mutations are relative to the held parent. */
#if defined(_WIN32)
typedef HANDLE osfs_handle_t;
#define OSFS_BAD_HANDLE INVALID_HANDLE_VALUE
/* A handle-relative rename reopens its destination directory for write access.
 * Share writes with that open while keeping pinned directories non-deletable. */
#define OSFS_SHARE_DIRECTORY (FILE_SHARE_READ | FILE_SHARE_WRITE)

typedef NTSTATUS (NTAPI *osfs_nt_create_t)(PHANDLE, ACCESS_MASK, POBJECT_ATTRIBUTES,
    PIO_STATUS_BLOCK, PLARGE_INTEGER, ULONG, ULONG, ULONG, ULONG, PVOID, ULONG);
typedef NTSTATUS (NTAPI *osfs_nt_set_info_t)(HANDLE, PIO_STATUS_BLOCK, PVOID, ULONG, ULONG);
typedef ULONG (NTAPI *osfs_nt_error_t)(NTSTATUS);

struct keel_osfs_root {
    osfs_handle_t handle;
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
    OSFS_NT_DISPOSITION_EX = 64,
    OSFS_NT_RENAME_EX = 65,
    OSFS_NT_RENAME_REPLACE = 1,
    OSFS_NT_RENAME_POSIX = 2,
    OSFS_NT_RENAME_READ_ONLY = 64,
    OSFS_NT_DELETE = 1,
    OSFS_NT_DELETE_POSIX = 2,
    OSFS_NT_DELETE_READ_ONLY = 16,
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

static bool osfs_unsupported_info(DWORD error) {
    return error == ERROR_INVALID_PARAMETER || error == ERROR_INVALID_FUNCTION ||
           error == ERROR_NOT_SUPPORTED || error == ERROR_INVALID_LEVEL;
}

static void osfs_close(osfs_handle_t handle) {
    CloseHandle(handle);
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
    root->handle = CreateFileW(wide, FILE_TRAVERSE | FILE_READ_ATTRIBUTES, OSFS_SHARE_DIRECTORY,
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
    /* Keep each directory pinned while resolving relative names. */
    keel_io_err_t result = osfs_nt_child(root, parent, name, FILE_TRAVERSE, OSFS_SHARE_DIRECTORY,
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
    keel_io_err_t result = osfs_nt_child(root, parent, name, FILE_TRAVERSE, OSFS_SHARE_DIRECTORY,
                                       OSFS_NT_CREATE, OSFS_NT_DIRECTORY, &child, &is_dir);
    if (result == KEEL_IO_OK) osfs_close(child);
    return result;
}

static keel_io_err_t osfs_open_file(keel_osfs_root_t* root, osfs_handle_t parent, const char* name,
                                  const char* relative, bool write, bool exclusive, osfs_handle_t* out) {
    (void)relative;
    bool is_dir;
    ACCESS_MASK access = write ? FILE_WRITE_DATA | FILE_APPEND_DATA : FILE_READ_DATA;
    if (exclusive) access |= DELETE | FILE_WRITE_ATTRIBUTES;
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
    ACCESS_MASK access = remove ? DELETE | FILE_WRITE_ATTRIBUTES : 0;
    keel_io_err_t result = osfs_nt_child(root, parent, name, access,
                                       FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                       OSFS_NT_OPEN, OSFS_NT_OPEN_REPARSE, &handle, &is_dir);
    if (result != KEEL_IO_OK) return result;
    if (is_dir && !allow_dir) result = KEEL_IO_INVALID_PATH;
    else if (remove) {
        ULONG flags = OSFS_NT_DELETE | OSFS_NT_DELETE_POSIX | OSFS_NT_DELETE_READ_ONLY;
        IO_STATUS_BLOCK io;
        NTSTATUS status = root->set_info(handle, &io, &flags, sizeof(flags), OSFS_NT_DISPOSITION_EX);
        if (status < 0) {
            const DWORD error = root->error(status);
            if (osfs_unsupported_info(error)) {
                FILE_DISPOSITION_INFO info = {TRUE};
                if (!SetFileInformationByHandle(handle, FileDispositionInfo, &info, sizeof(info)))
                    result = osfs_error(GetLastError());
            } else {
                result = osfs_error(error);
            }
        }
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
                                  const char* temp_name, char* relative, const char* name,
                                  bool replace_read_only) {
    (void)relative;
    struct {
        union { BOOLEAN replace; ULONG flags; } mode;
        HANDLE parent;
        ULONG name_bytes;
        wchar_t name[256];
    } rename_info = {0};
    int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, name, -1, rename_info.name, 256);
    if (!length) return KEEL_IO_INVALID_PATH;
    // A temporary file is already in the target directory. The native
    // basename-only form avoids a second target-directory open during rename.
    rename_info.parent = temp_name ? NULL : parent;
    rename_info.name_bytes = (ULONG)((length - 1) * sizeof(wchar_t));
    rename_info.mode.flags = OSFS_NT_RENAME_REPLACE | OSFS_NT_RENAME_POSIX;
    if (replace_read_only) rename_info.mode.flags |= OSFS_NT_RENAME_READ_ONLY;
    IO_STATUS_BLOCK io;
    NTSTATUS status = root->set_info(file, &io, &rename_info, sizeof(rename_info), OSFS_NT_RENAME_EX);
    if (status >= 0) return KEEL_IO_OK;
    DWORD error = root->error(status);
    // Some filesystem providers only implement the directory-relative form.
    if (temp_name && (error == ERROR_BAD_PATHNAME || osfs_unsupported_info(error))) {
        rename_info.parent = parent;
        status = root->set_info(file, &io, &rename_info, sizeof(rename_info), OSFS_NT_RENAME_EX);
        if (status >= 0) return KEEL_IO_OK;
        error = root->error(status);
    }
    if (osfs_unsupported_info(error)) {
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

static keel_io_err_t osfs_stat_on_device(osfs_handle_t handle, dev_t device, struct stat* out) {
    if (fstat(handle, out) != 0) return osfs_error(errno);
    return out->st_dev == device ? KEEL_IO_OK : KEEL_IO_PERMISSION_DENIED;
}

#if defined(__linux__)
static int osfs_open_beneath_resolve(osfs_handle_t root, const char* relative, int flags, mode_t mode,
                                     uint64_t extra_resolve) {
    const struct open_how how = {
        .flags = (uint64_t)flags,
        .mode = mode,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | extra_resolve,
    };
    int fd;
    do {
        fd = (int)syscall(SYS_openat2, root, relative, &how, sizeof(how));
    } while (fd < 0 && errno == EINTR);
    if (fd < 0 && errno == EAGAIN) errno = EACCES;
    return fd;
}

static int osfs_open_beneath(osfs_handle_t root, const char* relative, int flags, mode_t mode) {
    return osfs_open_beneath_resolve(root, relative, flags, mode, 0);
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
                                  const char* temp_name, char* relative, const char* name,
                                  bool replace_read_only) {
    (void)replace_read_only;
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

keel_io_err_t keel_osfs_init(keel_osfs_t* fs, const char* root_path) {
    if (!fs) return KEEL_IO_OTHER;
    fs->root = NULL;
    if (!(keel_cap_current().mask & (KEEL_CAP_FS_READ | KEEL_CAP_FS_WRITE))) return KEEL_IO_PERMISSION_DENIED;
    if (!root_path || !*root_path) return KEEL_IO_INVALID_PATH;
    keel_osfs_root_t* root = calloc(1, sizeof(*root));
    if (!root) return KEEL_IO_OTHER;
    root->handle = OSFS_BAD_HANDLE;
    fs->root = root;
    keel_io_err_t result = osfs_configure_root(root, root_path);
    if (result != KEEL_IO_OK) keel_osfs_destroy(fs);
    return result;
}

void keel_osfs_destroy(keel_osfs_t* fs) {
    if (!fs || !fs->root) return;
    keel_osfs_root_t* root = fs->root;
    if (root->handle != OSFS_BAD_HANDLE) osfs_close(root->handle);
#if defined(_WIN32)
    free(root->canonical);
#endif
    free(root);
    fs->root = NULL;
}

/* Keep fs first so releasing a pinned pointer can recover its owner.
 * The registry gate serializes ID allocation, pinning and removal. */
typedef struct osfs_owned {
    keel_osfs_t fs;
    struct osfs_owned* next;
    size_t references;
    uint64_t id;
} osfs_owned_t;

static keel_wait_gate_t osfs_owned_gate;
static osfs_owned_t* osfs_owned_roots;
static uint64_t osfs_last_root_id;

static osfs_owned_t** osfs_owned_link(uint64_t id) {
    osfs_owned_t** link = &osfs_owned_roots;
    while (*link && (*link)->id != id) link = &(*link)->next;
    return link;
}

int64_t keel_osfs_open_handle(const char* root_path, keel_io_err_t* status) {
    osfs_owned_t* owned = malloc(sizeof(*owned));
    if (!owned) {
        *status = KEEL_IO_OTHER;
        return 0;
    }
    *status = keel_osfs_init(&owned->fs, root_path);
    if (*status != KEEL_IO_OK) {
        free(owned);
        return 0;
    }
    owned->references = 1;
    keel_wait_gate_lock(&osfs_owned_gate);
    if (osfs_last_root_id == INT64_MAX) {
        keel_wait_gate_unlock(&osfs_owned_gate);
        keel_osfs_destroy(&owned->fs);
        free(owned);
        *status = KEEL_IO_OTHER;
        return 0;
    }
    uint64_t id = ++osfs_last_root_id;
    owned->id = id;
    owned->next = osfs_owned_roots;
    osfs_owned_roots = owned;
    keel_wait_gate_unlock(&osfs_owned_gate);
    return (int64_t)id;
}

keel_osfs_t* keel_osfs_acquire_handle(int64_t id) {
    if (id <= 0) return NULL;
    keel_wait_gate_lock(&osfs_owned_gate);
    osfs_owned_t* owned = *osfs_owned_link((uint64_t)id);
    if (owned) ++owned->references;
    keel_wait_gate_unlock(&osfs_owned_gate);
    return owned ? &owned->fs : NULL;
}

void keel_osfs_release_handle(keel_osfs_t* fs) {
    if (!fs) return;
    osfs_owned_t* owned = (osfs_owned_t*)fs;
    keel_wait_gate_lock(&osfs_owned_gate);
    size_t remaining = --owned->references;
    keel_wait_gate_unlock(&osfs_owned_gate);
    if (remaining == 0) {
        keel_osfs_destroy(&owned->fs);
        free(owned);
    }
}

void keel_fs_os_destroy(int64_t id) {
    keel_wait_gate_lock(&osfs_owned_gate);
    osfs_owned_t** link = osfs_owned_link((uint64_t)id);
    osfs_owned_t* owned = *link;
    if (owned) *link = owned->next;
    keel_wait_gate_unlock(&osfs_owned_gate);
    if (owned) keel_osfs_release_handle(&owned->fs);
}

typedef struct {
    keel_osfs_root_t* root;
    osfs_handle_t parent;
    char* storage;
    const char* leaf;
#if defined(_WIN32)
    osfs_handle_t* ancestors;
    size_t depth;
#else
    bool same_device;
    dev_t root_device;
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

static keel_io_err_t osfs_flush_directory(osfs_handle_t directory) {
#if defined(_WIN32)
    HANDLE writable = ReOpenFile(directory, FILE_WRITE_DATA, OSFS_SHARE_DIRECTORY,
                                 FILE_FLAG_BACKUP_SEMANTICS);
    if (writable == INVALID_HANDLE_VALUE) return osfs_error(GetLastError());
    keel_io_err_t result = osfs_flush(writable);
    osfs_close(writable);
    return result;
#else
    return osfs_flush(directory);
#endif
}

static keel_io_err_t osfs_commit_cache_parent(osfs_handle_t directory) {
    keel_io_err_t result = osfs_flush_directory(directory);
#if defined(__APPLE__)
    if (result == KEEL_IO_OK) {
        // fsync orders the writes, F_FULLFSYNC also drains the device write cache.
        int flushed;
        do {
            flushed = fcntl(directory, F_FULLFSYNC);
        } while (flushed < 0 && errno == EINTR);
        if (flushed < 0) result = osfs_error(errno);
    }
#endif
    return result;
}

static keel_io_err_t osfs_walk_path(keel_osfs_t* fs, keel_path_view_t path, bool mkdir_all,
                                   bool durable, osfs_walk_t* walk) {
    if (!fs || !fs->root) return KEEL_IO_CLOSED;
    walk->root = fs->root;
    walk->parent = fs->root->handle;
    keel_io_err_t result = osfs_copy_path(path, walk);
    if (result != KEEL_IO_OK) return result;
#if !defined(_WIN32)
    if (walk->same_device) {
        struct stat st;
        if (fstat(walk->parent, &st) != 0) return osfs_error(errno);
        walk->root_device = st.st_dev;
    }
#endif
    for (char* name = walk->storage; *name;) {
        char* slash = strchr(name, '/');
        if (!slash && !mkdir_all) {
            walk->leaf = name;
            return KEEL_IO_OK;
        }
        if (slash) *slash = '\0';
        osfs_handle_t child;
        result = osfs_open_dir(walk->root, walk->parent, name, walk->storage, &child);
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
#if !defined(_WIN32)
        // Check the held directory before a fallback openat can create a leaf.
        if (walk->same_device) {
            struct stat st;
            result = osfs_stat_on_device(child, walk->root_device, &st);
            if (result != KEEL_IO_OK) {
                osfs_close(child);
                return result;
            }
        }
#endif
        if (durable) {
            // Persist each directory's binding, including newly created shards.
            result = osfs_flush_directory(walk->parent);
            if (result != KEEL_IO_OK) {
                osfs_close(child);
                return result;
            }
        }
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
    return osfs_walk_path(fs, path, mkdir_all, false, walk);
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

keel_io_err_t keel_osfs_read_at_bytes(int64_t fs, const char* path, size_t path_len,
                                    uint64_t offset, uint8_t* data, size_t len, size_t* out_n) {
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_io_err_t result = keel_osfs_read_at(handle, (keel_path_view_t){path, path_len},
                                           offset, data, len, out_n);
    keel_osfs_release_handle(handle);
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

static int osfs_kind(int64_t fs, const char* path) {
    if (!fs || !path || !keel_cap_require(KEEL_CAP_FS_READ)) return 0;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(handle,
                                     (keel_path_view_t){path, strlen(path)}, false, &walk);
    int kind = 0;
    if (result == KEEL_IO_OK)
        result = osfs_entry_kind(walk.root, walk.parent, walk.storage, walk.leaf, &kind);
    osfs_walk_close(&walk);
    keel_osfs_release_handle(handle);
    return result == KEEL_IO_OK ? kind : 0;
}

int64_t keel_fs_os_exists(int64_t fs, const char* path) { return osfs_kind(fs, path) != 0; }
int64_t keel_fs_os_is_dir(int64_t fs, const char* path) { return osfs_kind(fs, path) == 2; }
int64_t keel_fs_os_is_file(int64_t fs, const char* path) { return osfs_kind(fs, path) == 1; }

int64_t keel_fs_os_rename(int64_t fs, const char* from, const char* to) {
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!fs || !from || !to) return KEEL_IO_OTHER;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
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
                                  target_walk.leaf, false);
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
    keel_osfs_release_handle(handle);
    return result;
}

/* These tags are shared with the streaming directory adapter in std.fs. */
enum { OSFS_KIND_OTHER, OSFS_KIND_FILE, OSFS_KIND_DIR, OSFS_KIND_SYMLINK };

typedef struct {
    char* name;
    int kind;
} osfs_name_t;

typedef struct {
    osfs_name_t* entries;
    size_t count, capacity, bytes, limit;
} osfs_names_t;

static int osfs_name_compare(const void* left, const void* right) {
    return strcmp(((const osfs_name_t*)left)->name, ((const osfs_name_t*)right)->name);
}

static void osfs_free_names(osfs_names_t* names) {
    for (size_t i = 0; i < names->count; ++i) free(names->entries[i].name);
    free(names->entries);
}

static keel_io_err_t osfs_add_name(osfs_names_t* names, const char* name, size_t len, int kind) {
    if (names->count == names->limit || len >= SIZE_MAX - names->bytes)
        return KEEL_IO_LIMIT_EXCEEDED;
    if (names->count == names->capacity) {
        if (names->capacity > SIZE_MAX / 2 / sizeof(*names->entries)) return KEEL_IO_LIMIT_EXCEEDED;
        size_t next = names->capacity ? names->capacity * 2 : 16;
        if (next > names->limit) next = names->limit;
        osfs_name_t* grown = realloc(names->entries, next * sizeof(*grown));
        if (!grown) return KEEL_IO_OTHER;
        names->entries = grown;
        names->capacity = next;
    }
    char* copy = malloc(len + 1);
    if (!copy) return KEEL_IO_OTHER;
    memcpy(copy, name, len);
    copy[len] = '\0';
    names->entries[names->count++] = (osfs_name_t){copy, kind};
    names->bytes += len + 1;
    return KEEL_IO_OK;
}

#if defined(_WIN32)
static keel_io_err_t osfs_read_names(osfs_handle_t dir, osfs_names_t* names) {
    _Alignas(FILE_ID_BOTH_DIR_INFO) unsigned char buffer[16384];
    FILE_INFO_BY_HANDLE_CLASS query = FileIdBothDirectoryRestartInfo;
    while (GetFileInformationByHandleEx(dir, query, buffer, sizeof(buffer))) {
        query = FileIdBothDirectoryInfo;
        const unsigned char* cursor = buffer;
        for (;;) {
            const FILE_ID_BOTH_DIR_INFO* entry = (const FILE_ID_BOTH_DIR_INFO*)cursor;
            const int units = (int)(entry->FileNameLength / sizeof(wchar_t));
            const wchar_t* wide = entry->FileName;
            const bool dot = units == 1 && wide[0] == L'.';
            const bool dotdot = units == 2 && wide[0] == L'.' && wide[1] == L'.';
            if (!dot && !dotdot) {
                char name[MAX_PATH * 4];
                const int len = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, wide, units,
                                                    name, sizeof(name), NULL, NULL);
                if (!len) return KEEL_IO_INVALID_PATH;
                const DWORD attributes = entry->FileAttributes;
                const int kind = attributes & FILE_ATTRIBUTE_REPARSE_POINT ? OSFS_KIND_SYMLINK :
                                 attributes & FILE_ATTRIBUTE_DIRECTORY ? OSFS_KIND_DIR : OSFS_KIND_FILE;
                keel_io_err_t result = osfs_add_name(names, name, (size_t)len, kind);
                if (result != KEEL_IO_OK) return result;
            }
            if (!entry->NextEntryOffset) break;
            cursor += entry->NextEntryOffset;
        }
    }
    DWORD error = GetLastError();
    return error == ERROR_NO_MORE_FILES ? KEEL_IO_OK : osfs_error(error);
}
#else
static int osfs_dirent_kind(int dir, const struct dirent* entry) {
    switch (entry->d_type) {
        case DT_REG: return OSFS_KIND_FILE;
        case DT_DIR: return OSFS_KIND_DIR;
        case DT_LNK: return OSFS_KIND_SYMLINK;
        case DT_UNKNOWN: {
            struct stat st;
            if (fstatat(dir, entry->d_name, &st, AT_SYMLINK_NOFOLLOW) != 0) return OSFS_KIND_OTHER;
            if (S_ISREG(st.st_mode)) return OSFS_KIND_FILE;
            if (S_ISDIR(st.st_mode)) return OSFS_KIND_DIR;
            if (S_ISLNK(st.st_mode)) return OSFS_KIND_SYMLINK;
            return OSFS_KIND_OTHER;
        }
        default: return OSFS_KIND_OTHER;
    }
}

static keel_io_err_t osfs_read_names(osfs_handle_t dir, osfs_names_t* names) {
    /* fdopendir owns its descriptor. Reset the cursor on each enumeration. */
    int scan;
    do {
        scan = fcntl(dir, F_DUPFD_CLOEXEC, 0);
    } while (scan < 0 && errno == EINTR);
    if (scan < 0) return osfs_error(errno);
    DIR* stream = fdopendir(scan);
    if (!stream) {
        keel_io_err_t result = osfs_error(errno);
        osfs_close(scan);
        return result;
    }
    rewinddir(stream);
    keel_io_err_t result;
    for (;;) {
        errno = 0;
        struct dirent* entry = readdir(stream);
        if (!entry) {
            result = errno ? osfs_error(errno) : KEEL_IO_OK;
            break;
        }
        if (!strcmp(entry->d_name, ".") || !strcmp(entry->d_name, "..")) continue;
        result = osfs_add_name(names, entry->d_name, strlen(entry->d_name), osfs_dirent_kind(scan, entry));
        if (result != KEEL_IO_OK) break;
    }
    closedir(stream);
    return result;
}
#endif

const char* keel_fs_os_read_dir(int64_t fs, const char* path) {
    if (!keel_cap_require(KEEL_CAP_FS_READ) || !fs || !path) return "";
    keel_path_view_t view = {.ptr = path, .len = strlen(path)};
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(handle, view, false, &walk);
    if (result != KEEL_IO_OK) {
        osfs_walk_close(&walk);
        keel_osfs_release_handle(handle);
        return "";
    }
    osfs_handle_t dir;
#if defined(_WIN32)
    bool is_dir;
    result = osfs_nt_child(walk.root, walk.parent, walk.leaf, FILE_LIST_DIRECTORY, FILE_SHARE_READ,
                           OSFS_NT_OPEN, OSFS_NT_DIRECTORY | OSFS_NT_OPEN_REPARSE, &dir, &is_dir);
#else
    result = osfs_open_dir(walk.root, walk.parent, walk.leaf, walk.storage, &dir);
#endif
    osfs_walk_close(&walk);
    keel_osfs_release_handle(handle);
    if (result != KEEL_IO_OK) return "";
    osfs_names_t names = {.limit = SIZE_MAX};
    result = osfs_read_names(dir, &names);
    osfs_close(dir);
    char* out = result == KEEL_IO_OK ? keel_rt_alloc_cstr(names.bytes) : NULL;
    if (out) {
        if (names.count) qsort(names.entries, names.count, sizeof(*names.entries), osfs_name_compare);
        char* dest = out;
        for (size_t i = 0; i < names.count; ++i) {
            size_t len = strlen(names.entries[i].name);
            memcpy(dest, names.entries[i].name, len);
            dest += len;
            *dest++ = '\n';
        }
        *dest = '\0';
    }
    osfs_free_names(&names);
    return out ? out : "";
}

/* The unique Keel File owns one stream. Workers borrow its handle and buffer
 * until synchronous offload returns. Capability checks run on the caller. */
enum {
    STREAM_READ = 1,
    STREAM_WRITE = 2,
    STREAM_CREATE = 4,
    STREAM_EXCLUSIVE = 8,
    STREAM_TRUNCATE = 16,
    STREAM_APPEND = 32,
    STREAM_INVALID_OPTIONS = 11,
    STREAM_ALREADY_EXISTS = 12,
    STREAM_NOT_A_FILE = 13,
    STREAM_NOT_A_DIRECTORY = 14,
};

typedef struct {
    osfs_handle_t handle;
    uint64_t cursor;
    int64_t mode;
    bool directory;
} osfs_stream_t;

typedef struct {
    keel_osfs_t* fs;
    keel_path_view_t path;
    int64_t mode;
} osfs_stream_open_t;

static keel_io_err_t osfs_stream_open_root(keel_osfs_root_t* root, osfs_handle_t* out) {
#if defined(_WIN32)
    *out = ReOpenFile(root->handle, FILE_LIST_DIRECTORY, OSFS_SHARE_DIRECTORY, FILE_FLAG_BACKUP_SEMANTICS);
    return *out == OSFS_BAD_HANDLE ? osfs_error(GetLastError()) : KEEL_IO_OK;
#else
    do {
        *out = openat(root->handle, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    } while (*out < 0 && errno == EINTR);
    return *out < 0 ? osfs_error(errno) : KEEL_IO_OK;
#endif
}

static int64_t osfs_stream_open_leaf(osfs_walk_t* walk, osfs_stream_t* file) {
    bool read = (file->mode & STREAM_READ) != 0;
    bool write = (file->mode & STREAM_WRITE) != 0;
    bool create = (file->mode & STREAM_CREATE) != 0;
    bool exclusive = (file->mode & STREAM_EXCLUSIVE) != 0;
#if defined(_WIN32)
    ACCESS_MASK access = (read ? FILE_READ_DATA : 0) | (write ? FILE_WRITE_DATA | FILE_APPEND_DATA : 0);
    ULONG disposition = exclusive ? OSFS_NT_CREATE : create ? OSFS_NT_OPEN_IF : OSFS_NT_OPEN;
    keel_io_err_t result = osfs_nt_child(walk->root, walk->parent, walk->leaf, access,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, disposition, OSFS_NT_OPEN_REPARSE,
        &file->handle, &file->directory);
    if (result == KEEL_IO_WOULD_BLOCK) return -STREAM_ALREADY_EXISTS;
    if (result != KEEL_IO_OK) return -(int64_t)result;
#else
    int flags = O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK | O_NOCTTY;
    flags |= write ? (read ? O_RDWR : O_WRONLY) : O_RDONLY;
    if (create) flags |= O_CREAT;
    if (exclusive) flags |= O_EXCL;
    int fd;
#if defined(__linux__)
    fd = osfs_open_beneath_resolve(walk->root->handle, walk->storage, flags, create ? 0600 : 0,
                                  RESOLVE_NO_XDEV);
    if (fd < 0 && errno != ENOSYS) {
        if (errno == EEXIST) return -STREAM_ALREADY_EXISTS;
        if (errno == EISDIR) return -STREAM_NOT_A_FILE;
        return -(int64_t)osfs_error(errno);
    }
    if (fd < 0)
#endif
    {
        keel_io_err_t confinement = osfs_check_parent(walk->root, walk->parent, walk->storage, walk->leaf);
        if (confinement != KEEL_IO_OK) return -(int64_t)confinement;
        do {
            fd = openat(walk->parent, walk->leaf, flags, 0600);
        } while (fd < 0 && errno == EINTR);
    }
    if (fd < 0) {
        if (errno == EEXIST) return -STREAM_ALREADY_EXISTS;
        if (errno == EISDIR) return -STREAM_NOT_A_FILE;
        return -(int64_t)osfs_error(errno);
    }
    struct stat st;
    keel_io_err_t result = osfs_stat_on_device(fd, walk->root_device, &st);
    if (result != KEEL_IO_OK) {
        osfs_close(fd);
        return -(int64_t)result;
    }
    if (!S_ISREG(st.st_mode) && !S_ISDIR(st.st_mode)) {
        osfs_close(fd);
        return -STREAM_NOT_A_FILE;
    }
    file->directory = S_ISDIR(st.st_mode);
    file->handle = fd;
#endif
    if (file->directory && (write || create)) return -STREAM_NOT_A_FILE;
    if (file->mode & STREAM_TRUNCATE) {
#if defined(_WIN32)
        /* A newly opened synchronous handle starts at offset zero. */
        if (!SetEndOfFile(file->handle)) return -(int64_t)osfs_error(GetLastError());
#else
        int result;
        do {
            result = ftruncate(file->handle, 0);
        } while (result < 0 && errno == EINTR);
        if (result < 0) return -(int64_t)osfs_error(errno);
#endif
    }
    return 0;
}

static int64_t osfs_stream_open_job(void* argument) {
    osfs_stream_open_t* job = argument;
    osfs_stream_t* file = calloc(1, sizeof(*file));
    if (!file) return -KEEL_IO_OTHER;
    file->handle = OSFS_BAD_HANDLE;
    file->mode = job->mode;
    int64_t result;
    if (job->path.len == 1 && job->path.ptr[0] == '.') {
        file->directory = true;
        result = job->mode == STREAM_READ ? -(int64_t)osfs_stream_open_root(job->fs->root, &file->handle)
                                          : -STREAM_NOT_A_FILE;
    } else {
#if defined(_WIN32)
        osfs_walk_t walk = {0};
#else
        osfs_walk_t walk = {.same_device = true};
#endif
        result = -(int64_t)osfs_walk(job->fs, job->path, false, &walk);
        if (result == 0) result = osfs_stream_open_leaf(&walk, file);
        osfs_walk_close(&walk);
    }
    if (result == 0) return (int64_t)(intptr_t)file;
    if (file->handle != OSFS_BAD_HANDLE) osfs_close(file->handle);
    free(file);
    return result;
}

int64_t keel_fs_stream_open(int64_t fs, const char* path, int64_t path_len, int64_t mode) {
    if (!fs) return -KEEL_IO_CLOSED;
    if (!path || path_len <= 0 || (uint64_t)path_len > SIZE_MAX) return -KEEL_IO_INVALID_PATH;
    if ((mode & ~(STREAM_READ | STREAM_WRITE | STREAM_CREATE | STREAM_EXCLUSIVE |
                  STREAM_TRUNCATE | STREAM_APPEND)) ||
        !(mode & (STREAM_READ | STREAM_WRITE)) ||
        ((mode & (STREAM_TRUNCATE | STREAM_APPEND)) && !(mode & STREAM_WRITE)) ||
        ((mode & STREAM_EXCLUSIVE) && !(mode & STREAM_CREATE)))
        return -STREAM_INVALID_OPTIONS;
    if (((mode & STREAM_READ) && !keel_cap_require(KEEL_CAP_FS_READ)) ||
        ((mode & (STREAM_WRITE | STREAM_CREATE)) && !keel_cap_require(KEEL_CAP_FS_WRITE)))
        return -KEEL_IO_PERMISSION_DENIED;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    if (!handle) return -KEEL_IO_CLOSED;
    osfs_stream_open_t job = {handle, {path, (size_t)path_len}, mode};
    int64_t result = keel_ffi_offload_blocking(osfs_stream_open_job, &job);
    keel_osfs_release_handle(handle);
    return result;
}

static keel_io_err_t osfs_stream_append(osfs_handle_t handle, const uint8_t* data,
                                        size_t len, size_t* count) {
#if defined(_WIN32)
    OVERLAPPED end = {.Offset = UINT32_MAX, .OffsetHigh = UINT32_MAX};
    DWORD written;
    if (!WriteFile(handle, data, (DWORD)len, &written, &end)) return osfs_error(GetLastError());
    *count = written;
#else
    ssize_t written;
    do {
        written = write(handle, data, len);
    } while (written < 0 && errno == EINTR);
    if (written < 0) return osfs_error(errno);
    *count = (size_t)written;
#endif
    return KEEL_IO_OK;
}

#if !defined(_WIN32)
/* Linux pwrite inherits O_APPEND. Switch modes on this private file
 * description before writing so positional writes still honor their offset. */
static keel_io_err_t osfs_stream_set_append(osfs_handle_t handle, bool append) {
    int flags;
    do {
        flags = fcntl(handle, F_GETFL);
    } while (flags < 0 && errno == EINTR);
    if (flags < 0) return osfs_error(errno);
    int wanted = append ? flags | O_APPEND : flags & ~O_APPEND;
    if (flags == wanted) return KEEL_IO_OK;
    int result;
    do {
        result = fcntl(handle, F_SETFL, wanted);
    } while (result < 0 && errno == EINTR);
    return result < 0 ? osfs_error(errno) : KEEL_IO_OK;
}
#endif

typedef struct {
    osfs_stream_t* file;
    int64_t offset;
    size_t length;
    uint8_t* data;
    bool write;
} osfs_stream_transfer_t;

static int64_t osfs_stream_transfer_job(void* argument) {
    osfs_stream_transfer_t* job = argument;
    osfs_stream_t* file = job->file;
    bool sequential = job->offset == -1;
    bool append = job->write && (job->offset == -2 || (sequential && (file->mode & STREAM_APPEND)));
    uint64_t offset = sequential ? file->cursor : (uint64_t)job->offset;
    if (!append && !osfs_valid_range(offset, job->length)) return -KEEL_IO_LIMIT_EXCEEDED;
    size_t count = 0;
    keel_io_err_t result;
    if (job->write) {
#if !defined(_WIN32)
        result = osfs_stream_set_append(file->handle, append);
        if (result != KEEL_IO_OK) return -(int64_t)result;
#endif
        result = append ? osfs_stream_append(file->handle, job->data, job->length, &count)
                        : osfs_write_chunk(file->handle, offset, job->data, job->length, &count);
        if (result == KEEL_IO_OK && !count) result = KEEL_IO_OTHER;
    } else {
        result = osfs_read_chunk(file->handle, offset, job->data, job->length, &count);
    }
    if (result != KEEL_IO_OK) return -(int64_t)result;
    if (sequential && !append) file->cursor += count;
    return (int64_t)count;
}

static int64_t osfs_stream_transfer(int64_t raw, int64_t offset, int64_t len,
                                    int64_t bytes, bool write) {
    osfs_stream_t* file = (osfs_stream_t*)(intptr_t)raw;
    if (!file) return -KEEL_IO_CLOSED;
    if (file->directory) return -STREAM_NOT_A_FILE;
    if (write ? !(file->mode & STREAM_WRITE) || !keel_cap_require(KEEL_CAP_FS_WRITE)
              : !(file->mode & STREAM_READ) || !keel_cap_require(KEEL_CAP_FS_READ))
        return -KEEL_IO_PERMISSION_DENIED;
    if (offset < (write ? -2 : -1) || len < 0 || !bytes ||
        len > (write ? keel_bytes_len(bytes) : keel_bytes_capacity(bytes)))
        return -KEEL_IO_LIMIT_EXCEEDED;
    if (!len) return 0;
    size_t chunk = (uint64_t)len > OSFS_CHUNK_LIMIT ? OSFS_CHUNK_LIMIT : (size_t)len;
    uint8_t* data = (uint8_t*)keel_bytes_data(bytes);
    if (!data) return -KEEL_IO_OTHER;
    osfs_stream_transfer_t job = {file, offset, chunk, data, write};
    return keel_ffi_offload_blocking(osfs_stream_transfer_job, &job);
}

int64_t keel_fs_stream_read(int64_t file, int64_t offset, int64_t len, int64_t bytes) {
    return osfs_stream_transfer(file, offset, len, bytes, false);
}

int64_t keel_fs_stream_write(int64_t file, int64_t offset, int64_t bytes) {
    return osfs_stream_transfer(file, offset, bytes ? keel_bytes_len(bytes) : 0, bytes, true);
}

typedef struct {
    osfs_handle_t handle;
    bool data_only;
} osfs_stream_sync_t;

static int64_t osfs_stream_sync_job(void* argument) {
    osfs_stream_sync_t* job = argument;
#if defined(__linux__)
    if (job->data_only) {
        int result;
        do {
            result = fdatasync(job->handle);
        } while (result < 0 && errno == EINTR);
        return result < 0 ? -(int64_t)osfs_error(errno) : 0;
    }
#endif
    /* Darwin and Win32 use their full flush when data-only sync is requested. */
    return -(int64_t)osfs_flush(job->handle);
}

int64_t keel_fs_stream_sync(int64_t raw, bool data_only) {
    osfs_stream_t* file = (osfs_stream_t*)(intptr_t)raw;
    if (!file) return -KEEL_IO_CLOSED;
    if (file->directory) return -STREAM_NOT_A_FILE;
    if (!(file->mode & STREAM_WRITE) || !keel_cap_require(KEEL_CAP_FS_WRITE))
        return -KEEL_IO_PERMISSION_DENIED;
    osfs_stream_sync_t job = {file->handle, data_only};
    return keel_ffi_offload_blocking(osfs_stream_sync_job, &job);
}

static int64_t osfs_stream_size_job(void* argument) {
    osfs_stream_t* file = argument;
    uint64_t size;
    keel_io_err_t result = osfs_file_size(file->handle, &size);
    if (result != KEEL_IO_OK) return -(int64_t)result;
    return size > INT64_MAX ? -KEEL_IO_LIMIT_EXCEEDED : (int64_t)size;
}

int64_t keel_fs_stream_metadata(int64_t raw) {
    osfs_stream_t* file = (osfs_stream_t*)(intptr_t)raw;
    if (!file) return -KEEL_IO_CLOSED;
    uint64_t caps = keel_cap_current().mask;
    if (!(((file->mode & STREAM_READ) && (caps & KEEL_CAP_FS_READ)) ||
          ((file->mode & STREAM_WRITE) && (caps & KEEL_CAP_FS_WRITE))))
        return -KEEL_IO_PERMISSION_DENIED;
    if (file->directory) return -1;
    return keel_ffi_offload_blocking(osfs_stream_size_job, file);
}

typedef struct {
    osfs_handle_t handle;
    size_t limit;
} osfs_stream_scan_t;

static int64_t osfs_stream_scan_job(void* argument) {
    osfs_stream_scan_t* job = argument;
    osfs_names_t* names = calloc(1, sizeof(*names));
    if (!names) return -KEEL_IO_OTHER;
    names->limit = job->limit;
    keel_io_err_t result = osfs_read_names(job->handle, names);
    if (result == KEEL_IO_OK) return (int64_t)(intptr_t)names;
    osfs_free_names(names);
    free(names);
    return -(int64_t)result;
}

int64_t keel_fs_stream_readdir(int64_t raw, int64_t limit) {
    osfs_stream_t* file = (osfs_stream_t*)(intptr_t)raw;
    if (!file) return -KEEL_IO_CLOSED;
    if (!file->directory) return -STREAM_NOT_A_DIRECTORY;
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return -KEEL_IO_PERMISSION_DENIED;
    if (limit < 0 || (uint64_t)limit > SIZE_MAX) return -KEEL_IO_LIMIT_EXCEEDED;
    osfs_stream_scan_t job = {file->handle, (size_t)limit};
    return keel_ffi_offload_blocking(osfs_stream_scan_job, &job);
}

int64_t keel_fs_stream_dir_count(int64_t raw) {
    const osfs_names_t* names = (const osfs_names_t*)(intptr_t)raw;
    return (int64_t)names->count;
}

const char* keel_fs_stream_dir_name(int64_t raw, int64_t index) {
    const osfs_names_t* names = (const osfs_names_t*)(intptr_t)raw;
    const char* name = names->entries[index].name;
    return keel_utf8_validate((const uint8_t*)name, strlen(name)) ? name : "";
}

int64_t keel_fs_stream_dir_kind(int64_t raw, int64_t index) {
    const osfs_names_t* names = (const osfs_names_t*)(intptr_t)raw;
    return names->entries[index].kind;
}

void keel_fs_stream_dir_destroy(int64_t raw) {
    osfs_names_t* names = (osfs_names_t*)(intptr_t)raw;
    osfs_free_names(names);
    free(names);
}

static int64_t osfs_stream_close_job(void* argument) {
    osfs_stream_t* file = argument;
#if defined(_WIN32)
    return CloseHandle(file->handle) ? 0 : -(int64_t)osfs_error(GetLastError());
#else
    /* Never retry close on EINTR. The descriptor may already be reused. */
    return close(file->handle) == 0 ? 0 : -(int64_t)osfs_error(errno);
#endif
}

int64_t keel_fs_stream_close(int64_t raw) {
    osfs_stream_t* file = (osfs_stream_t*)(intptr_t)raw;
    if (!file) return -KEEL_IO_CLOSED;
    int64_t result = keel_ffi_offload_blocking(osfs_stream_close_job, file);
    free(file);
    return result;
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
            result = osfs_replace(walk.root, file, walk.parent, name, walk.storage, walk.leaf, false);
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

int64_t keel_fs_cache_crc32(int64_t bytes_handle) {
    if (!bytes_handle) return -1;
    const uint8_t* data = (const uint8_t*)keel_bytes_data(bytes_handle);
    int64_t len = keel_bytes_len(bytes_handle);
    if (len < 0 || (len && !data) || (uint64_t)len > SIZE_MAX) return -1;
    return (int64_t)keel_crc32(data, (size_t)len);
}

/* Commit staged contents before exposing them, then commit the target name
 * before the caller can publish anything that references it. */
int64_t keel_fs_os_cache_publish(int64_t fs, const char* path, const char* digest,
                                 int64_t bytes_handle) {
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    if (!path || !digest || strlen(digest) != 64 ||
        strspn(digest, "0123456789abcdef") != 64) return KEEL_IO_INVALID_PATH;
    if (!bytes_handle) return KEEL_IO_OTHER;
    const uint8_t* data = (const uint8_t*)keel_bytes_data(bytes_handle);
    int64_t len = keel_bytes_len(bytes_handle);
    if (len < 0 || (len && !data) || (uint64_t)len > SIZE_MAX) return KEEL_IO_OTHER;

    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    osfs_walk_t stage = {0}, target = {0};
    keel_io_err_t result = osfs_walk_path(handle, (keel_path_view_t){path, strlen(path)},
                                         false, true, &target);
    if (result == KEEL_IO_OK)
        result = keel_osfs_mkdir_all(handle, (keel_path_view_t){"cas/v2/tmp", 10});
    if (result == KEEL_IO_OK)
        result = osfs_walk(handle, (keel_path_view_t){"cas/v2/tmp/stage", 16}, false, &stage);
    if (result != KEEL_IO_OK) goto done;

    unsigned long long pid, tid = 0;
#if defined(_WIN32)
    pid = GetCurrentProcessId();
    tid = GetCurrentThreadId();
#else
    pid = (unsigned long long)getpid();
#if defined(__APPLE__)
    uint64_t thread_id = 0;
    pthread_threadid_np(NULL, &thread_id);
    tid = thread_id;
#elif defined(__linux__)
    tid = (unsigned long long)syscall(SYS_gettid);
#endif
#endif
    char name[128];
    osfs_handle_t file;
    for (int attempt = 0; attempt < OSFS_TEMP_ATTEMPTS; ++attempt) {
        uint64_t random;
        if (!osfs_entropy(&random)) {
            result = KEEL_IO_OTHER;
            break;
        }
        snprintf(name, sizeof(name), "%s.%llu.%llu.%016llx.tmp", digest, pid, tid,
                 (unsigned long long)random);
        result = osfs_open_file(stage.root, stage.parent, name, NULL, true, true, &file);
        if (result != KEEL_IO_WOULD_BLOCK) break;
    }
    if (result != KEEL_IO_OK) goto done;

    size_t written = 0;
    result = osfs_write_from(file, 0, data, (size_t)len, &written);
#if defined(_WIN32)
    if (result == KEEL_IO_OK) {
        FILE_BASIC_INFO info = {0};
        info.FileAttributes = FILE_ATTRIBUTE_READONLY;
        if (!SetFileInformationByHandle(file, FileBasicInfo, &info, sizeof(info)))
            result = osfs_error(GetLastError());
    }
    if (result == KEEL_IO_OK) result = osfs_flush(file);
    if (result == KEEL_IO_OK)
        result = osfs_replace(target.root, file, target.parent, NULL, NULL, target.leaf, true);
    if (result != KEEL_IO_OK) {
        FILE_BASIC_INFO info = {0};
        info.FileAttributes = FILE_ATTRIBUTE_NORMAL;
        SetFileInformationByHandle(file, FileBasicInfo, &info, sizeof(info));
        osfs_discard_temp(stage.root, file, stage.parent, name, stage.storage, stage.leaf);
    }
    osfs_close(file);
#else
    if (result == KEEL_IO_OK && fchmod(file, 0444) != 0) result = osfs_error(errno);
    if (result == KEEL_IO_OK) result = osfs_flush(file);
    if (result == KEEL_IO_OK)
        result = osfs_check_temp(stage.root, file, stage.parent, name, stage.storage, stage.leaf);
    if (result == KEEL_IO_OK)
        result = osfs_check_parent(target.root, target.parent, target.storage, target.leaf);
    if (result == KEEL_IO_OK && renameat(stage.parent, name, target.parent, target.leaf) != 0)
        result = osfs_error(errno);
    if (result != KEEL_IO_OK) unlinkat(stage.parent, name, 0);
    if (close(file) != 0 && result == KEEL_IO_OK) result = osfs_error(errno);
#endif
    if (result == KEEL_IO_OK) result = osfs_commit_cache_parent(target.parent);

done:
    osfs_walk_close(&target);
    osfs_walk_close(&stage);
    keel_osfs_release_handle(handle);
    return result;
}

int64_t keel_fs_os_cache_sync_parent(int64_t fs, const char* path) {
    if (!path) return KEEL_IO_INVALID_PATH;
    if (!keel_cap_require(KEEL_CAP_FS_WRITE)) return KEEL_IO_PERMISSION_DENIED;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk_path(handle,
        (keel_path_view_t){path, strlen(path)}, false, true, &walk);
    if (result == KEEL_IO_OK) result = osfs_commit_cache_parent(walk.parent);
    osfs_walk_close(&walk);
    keel_osfs_release_handle(handle);
    return result;
}

static keel_io_err_t osfs_copy_file(osfs_handle_t source, osfs_handle_t target, uint64_t length) {
    const size_t capacity = 65536;
    uint8_t* buffer = malloc(capacity);
    if (!buffer) return KEEL_IO_OTHER;
    keel_io_err_t result = KEEL_IO_OK;
    for (uint64_t offset = 0; offset < length;) {
        size_t requested = length - offset < capacity ? (size_t)(length - offset) : capacity;
        size_t count = 0;
        result = osfs_read_into(source, offset, buffer, requested, &count);
        if (result != KEEL_IO_OK || count != requested) {
            if (result == KEEL_IO_OK) result = KEEL_IO_OTHER;
            break;
        }
        count = 0;
        result = osfs_write_from(target, offset, buffer, requested, &count);
        if (result != KEEL_IO_OK) break;
        offset += requested;
    }
    free(buffer);
    return result;
}

int64_t keel_fs_os_materialize(int64_t from, const char* source, int64_t to, const char* path,
                               int64_t limit, int64_t mode) {
    if (!source || !path || limit < 0 || mode < 0 || mode > 0777 ||
        !keel_cap_require(KEEL_CAP_FS_WRITE)) return -1;
    keel_osfs_t* source_fs = keel_osfs_acquire_handle(from);
    osfs_handle_t input;
    keel_io_err_t result = osfs_open_read(source_fs,
        (keel_path_view_t){source, strlen(source)}, &input);
    keel_osfs_release_handle(source_fs);
    if (result != KEEL_IO_OK) return -1;
    keel_osfs_t* target_fs = keel_osfs_acquire_handle(to);
    uint64_t size = 0;
    bool cloned = false;
    osfs_walk_t target = {0};
    result = osfs_file_size(input, &size);
    if (result != KEEL_IO_OK || size > (uint64_t)limit) {
        result = KEEL_IO_LIMIT_EXCEEDED;
        goto done;
    }
    result = osfs_walk(target_fs, (keel_path_view_t){path, strlen(path)}, false, &target);
    if (result != KEEL_IO_OK) goto done;
    result = osfs_target(target.root, target.parent, target.storage, target.leaf, false, false);
    if (result != KEEL_IO_OK && result != KEEL_IO_NOT_FOUND) goto done;

    osfs_handle_t temporary;
    char name[OSFS_TEMP_FILE_CAPACITY];
    for (int attempt = 0; attempt < OSFS_TEMP_ATTEMPTS; ++attempt) {
        result = KEEL_IO_OTHER;
        if (!osfs_temp_name(name, sizeof(name))) break;
        if (!strcmp(name, target.leaf)) {
            result = KEEL_IO_WOULD_BLOCK;
            continue;
        }
#if !defined(_WIN32)
        result = osfs_check_parent(target.root, target.parent, target.storage, target.leaf);
        if (result != KEEL_IO_OK) break;
#endif
#if defined(__APPLE__)
        /* fclonefileat is the descriptor-relative clonefile(2) variant. */
        if (fclonefileat(input, target.parent, name, CLONE_NOFOLLOW) == 0) {
            cloned = true;
            result = osfs_open_file(target.root, target.parent, name, NULL, false, false, &temporary);
            if (result != KEEL_IO_OK) unlinkat(target.parent, name, 0);
            break;
        }
        int clone_error = errno;
        if (clone_error == EEXIST) {
            result = KEEL_IO_WOULD_BLOCK;
            continue;
        }
        if (clone_error != EXDEV && clone_error != ENOTSUP && clone_error != EINVAL &&
            clone_error != ENOSYS && clone_error != EOPNOTSUPP) {
            result = osfs_error(clone_error);
            break;
        }
#endif
        result = osfs_open_file(target.root, target.parent, name, NULL, true, true, &temporary);
        if (result != KEEL_IO_WOULD_BLOCK) break;
    }
    if (result != KEEL_IO_OK) goto done;

    if (!cloned) result = osfs_copy_file(input, temporary, size);
#if defined(_WIN32)
    if (result == KEEL_IO_OK && !(mode & 0200)) {
        FILE_BASIC_INFO info = {0};
        info.FileAttributes = FILE_ATTRIBUTE_READONLY;
        if (!SetFileInformationByHandle(temporary, FileBasicInfo, &info, sizeof(info)))
            result = osfs_error(GetLastError());
    }
#else
    if (result == KEEL_IO_OK && fchmod(temporary, (mode_t)mode) != 0) result = osfs_error(errno);
#endif
    if (result == KEEL_IO_OK)
        result = osfs_replace(target.root, temporary, target.parent, name, target.storage, target.leaf, true);
    if (result != KEEL_IO_OK)
        osfs_discard_temp(target.root, temporary, target.parent, name, target.storage, target.leaf);
    osfs_close(temporary);

done:
    osfs_walk_close(&target);
    keel_osfs_release_handle(target_fs);
    osfs_close(input);
    return result == KEEL_IO_OK ? (int64_t)cloned : -1;
}

int64_t keel_fs_os_cache_lock(int64_t fs, const char* path, int64_t exclusive) {
    if (!path || !keel_cap_require(KEEL_CAP_FS_WRITE)) return 0;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(handle,
        (keel_path_view_t){path, strlen(path)}, false, &walk);
    int64_t lock = 0;
    if (result != KEEL_IO_OK) goto done;
#if defined(_WIN32)
    osfs_handle_t file;
    bool directory;
    result = osfs_nt_child(walk.root, walk.parent, walk.leaf, FILE_READ_DATA | FILE_WRITE_DATA,
        FILE_SHARE_READ | FILE_SHARE_WRITE, OSFS_NT_OPEN_IF, OSFS_NT_OPEN_REPARSE, &file, &directory);
    if (result == KEEL_IO_OK) {
        OVERLAPPED range = {0};
        DWORD flags = LOCKFILE_FAIL_IMMEDIATELY | (exclusive ? LOCKFILE_EXCLUSIVE_LOCK : 0);
        if (!directory && LockFileEx(file, flags, 0, MAXDWORD, MAXDWORD, &range))
            lock = (int64_t)(intptr_t)file;
        else osfs_close(file);
    }
#else
    result = osfs_check_parent(walk.root, walk.parent, walk.storage, walk.leaf);
    if (result != KEEL_IO_OK) goto done;
    int file = openat(walk.parent, walk.leaf, O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK | O_CREAT | O_RDWR, 0600);
    if (file >= 0) {
        struct stat info;
        int flags = (exclusive ? LOCK_EX : LOCK_SH) | LOCK_NB;
        if (fstat(file, &info) == 0 && S_ISREG(info.st_mode) && flock(file, flags) == 0)
            lock = (int64_t)file + 1;
        else osfs_close(file);
    }
#endif

done:
    osfs_walk_close(&walk);
    keel_osfs_release_handle(handle);
    return lock;
}

#if defined(_WIN32)
static bool osfs_cache_stale(osfs_handle_t file, int64_t debounce, FILETIME* now) {
    FILETIME modified;
    if (!GetFileTime(file, NULL, NULL, &modified)) return false;
    GetSystemTimeAsFileTime(now);
    uint64_t current = ((uint64_t)now->dwHighDateTime << 32) | now->dwLowDateTime;
    uint64_t last = ((uint64_t)modified.dwHighDateTime << 32) | modified.dwLowDateTime;
    return current > last && (current - last) / 10000000 > (uint64_t)debounce;
}
#else
static bool osfs_cache_stale(const struct stat* info, int64_t debounce) {
    time_t now = time(NULL);
    return S_ISREG(info->st_mode) && now != (time_t)-1 &&
           difftime(now, info->st_mtime) > (double)debounce;
}
#endif

void keel_fs_os_cache_touch(int64_t fs, const char* path, int64_t debounce) {
    if (!path || debounce < 0 || !keel_cap_require(KEEL_CAP_FS_WRITE)) return;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    osfs_walk_t walk = {0};
    keel_io_err_t result = osfs_walk(handle,
        (keel_path_view_t){path, strlen(path)}, false, &walk);
    if (result != KEEL_IO_OK) goto done;
#if defined(_WIN32)
    osfs_handle_t file;
    bool directory;
    result = osfs_nt_child(walk.root, walk.parent, walk.leaf, FILE_READ_DATA | FILE_WRITE_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, OSFS_NT_OPEN,
        OSFS_NT_OPEN_REPARSE, &file, &directory);
    if (result == KEEL_IO_OK) {
        FILETIME now;
        if (!directory && osfs_cache_stale(file, debounce, &now)) {
            // Lock a byte beyond the data so normal Windows reads can proceed.
            OVERLAPPED range = {0};
            range.OffsetHigh = 0x40000000;
            if (LockFileEx(file, LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
                           0, 1, 0, &range) && osfs_cache_stale(file, debounce, &now)) {
                SetFileTime(file, NULL, NULL, &now);
            }
        }
        osfs_close(file);
    }
#else
    struct stat info;
    if (osfs_check_parent(walk.root, walk.parent, walk.storage, walk.leaf) == KEEL_IO_OK &&
        fstatat(walk.parent, walk.leaf, &info, AT_SYMLINK_NOFOLLOW) == 0 &&
        osfs_cache_stale(&info, debounce)) {
        osfs_handle_t file;
        result = osfs_open_file(walk.root, walk.parent, walk.leaf, walk.storage, false, false, &file);
        if (result != KEEL_IO_OK) goto done;
        // Check the opened inode under its lock and update that same inode.
        if (flock(file, LOCK_EX | LOCK_NB) == 0 && fstat(file, &info) == 0 &&
            osfs_cache_stale(&info, debounce)) {
            struct timespec times[2] = {{0, UTIME_OMIT}, {0, UTIME_NOW}};
            futimens(file, times);
        }
        osfs_close(file);
    }
#endif

done:
    osfs_walk_close(&walk);
    keel_osfs_release_handle(handle);
}

static int64_t osfs_cache_available(keel_osfs_t* handle) {
#if defined(_WIN32)
    ULARGE_INTEGER length;
    if (!GetDiskFreeSpaceExW(handle->root->canonical, &length, NULL, NULL)) return -1;
    uint64_t available = length.QuadPart;
#else
    struct statvfs info;
    if (fstatvfs(handle->root->handle, &info) != 0) return -1;
    uint64_t block = info.f_frsize ? info.f_frsize : info.f_bsize;
    if (block && info.f_bavail > (uint64_t)INT64_MAX / block) return INT64_MAX;
    uint64_t available = (uint64_t)info.f_bavail * block;
#endif
    return available > INT64_MAX ? INT64_MAX : (int64_t)available;
}

int64_t keel_fs_os_cache_available(int64_t fs) {
    if (!keel_cap_require(KEEL_CAP_FS_READ)) return -1;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    if (!handle) return -1;
    int64_t available = osfs_cache_available(handle);
    keel_osfs_release_handle(handle);
    return available;
}

static keel_io_err_t osfs_remove_file(void* ctx, bool read_only, keel_path_view_t path) {
    return read_only ? KEEL_IO_READ_ONLY : osfs_remove_entry(ctx, path, false);
}

keel_fs_t keel_osfs_as_fs(keel_osfs_t* fs) {
    return (keel_fs_t){fs, false, osfs_read_bounded, osfs_write_atomic, osfs_remove_file};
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
