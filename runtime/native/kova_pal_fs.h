#pragma once

#include "kova/runtime/rt_fs.h"

enum {
    PAL_FS_READ = 1, PAL_FS_WRITE = 2, PAL_FS_CREATE = 4, PAL_FS_EXCLUSIVE = 8,
    PAL_FS_DIR = 64, PAL_FS_STAT = 128, PAL_FS_DELETE = 256,
    PAL_FS_LOCK = 512, PAL_FS_TOUCH = 1024
};
enum { PAL_FS_UNSUPPORTED = 15, PAL_FS_NOT_FILE = 13 };

typedef struct {
    uint64_t device, inode, size;
    int64_t mtime_ns, ctime_ns;
    uint32_t mode;
    int32_t kind;
} keel_pal_fs_info;

const char *keel_pal_fs_empty(void);
uintptr_t *keel_pal_fs_callback_slot(void);
uint64_t *keel_pal_fs_registry_lock(void);
void keel_pal_fs_registry_unlock(void);
int64_t keel_pal_fs_open_root(const char *path);
int64_t keel_pal_fs_open_child(int64_t parent, const char *name, uint32_t mode);
int64_t keel_pal_fs_open_beneath(int64_t root, const char *relative, uint32_t mode);
int keel_pal_fs_stat(int64_t fd, const char *name, keel_pal_fs_info *out);
keel_pal_fs_info keel_pal_fs_info_at(int64_t fd, const char *name);
int keel_pal_fs_errno(void);
int keel_pal_fs_getpath(int64_t fd, char path[1024]);
/* Windows returns the backup name in stage (39 bytes) on success or
 * negative (original displaced, restore failed). On positive failure an
 * empty stage indicates that held was consumed and cleanup attempted. */
#ifdef _WIN32
int keel_pal_fs_restore_missing(int64_t parent, const char *backup, const char *target,
                                uint64_t device, uint64_t inode);
#endif
int keel_pal_fs_exchange_held(int64_t parent, int64_t held, char *stage, const char *target);
int keel_pal_fs_sync(int64_t fd, int kind);
int keel_pal_fs_append_mode(int64_t fd, bool append);
int keel_pal_fs_clone(int64_t fd, int64_t parent, const char *name);
uintptr_t keel_pal_fs_scan(int64_t file);
/* The caller retains a private, readable directory until scan_close. */
uintptr_t keel_pal_fs_scan_borrowed(int64_t file);
const char *keel_pal_fs_scan_next(uintptr_t cursor, int *kind);
void keel_pal_fs_scan_close(uintptr_t cursor);
int keel_pal_fs_touch(int64_t file);
int64_t keel_pal_fs_available(int64_t file);

#ifdef _WIN32
int keel_pal_fs_close(int64_t fd);
int keel_pal_fs_mkdir(int64_t parent, const char *name);
int keel_pal_fs_unlink(int64_t opened, int64_t parent, const char *name, bool directory);
int keel_pal_fs_rename(int64_t file, int64_t source, const char *from,
                       int64_t parent, const char *to, bool readonly);
int64_t keel_pal_fs_transfer(int64_t file, int64_t offset, void *data, size_t size, int kind);
int keel_pal_fs_truncate(int64_t file);
int keel_pal_fs_chmod(int64_t file, int mode);
bool keel_pal_fs_entropy(void *bytes, size_t size);
int keel_pal_fs_lock(int64_t file, int kind);
#endif
