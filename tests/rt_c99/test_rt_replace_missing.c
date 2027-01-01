#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "failed: %s\n", #expr); abort(); } } while (0)

static int restore_attempts;
static BOOL displace_original(const wchar_t *live, const wchar_t *saved) {
    CHECK(MoveFileExW(live, saved, 0));
    SetLastError(ERROR_UNABLE_TO_MOVE_REPLACEMENT_2);
    return FALSE;
}

static BOOL fail_restore(DWORD flags) {
    CHECK(flags == 0);
    ++restore_attempts;
    SetLastError(ERROR_SHARING_VIOLATION);
    return FALSE;
}

/* Supply the PAL in this executable in place of the static archive member.
 * Only the initial exchange and immediate recovery are faulted. */
#define ReplaceFileW(live, source, saved, flags, exclude, reserved) displace_original(live, saved)
#define MoveFileExW(saved, live, flags) fail_restore(flags)
#include "../../runtime/native/kova_pal_fs.c"
#undef MoveFileExW
#undef ReplaceFileW

int main(void) {
    char root[64];
    snprintf(root, sizeof(root), "replace-missing-%lu", (unsigned long)GetCurrentProcessId());
    CHECK(CreateDirectoryA(root, NULL));
    int64_t fs = keel_fs_os_open(root);
    CHECK(fs > 0);
    CHECK(keel_fs_os_write_atomic(fs, "live", "original") == KEEL_IO_OK);
    int64_t parent = keel_pal_fs_open_root(root);
    keel_pal_fs_info original, current;
    CHECK(parent >= 0 && !keel_pal_fs_stat(parent, "live", &original));
    uintptr_t snapshot = keel_fs_os_snapshot(fs, "live");
    CHECK(snapshot);
    CHECK(keel_fs_os_replace_checked(fs, "live", snapshot, "original", "edit") < 0);
    CHECK(restore_attempts == 1);
    CHECK(keel_pal_fs_stat(parent, "live", &current) == KEEL_IO_NOT_FOUND);

    /* Wrong rollback bytes and a concurrent save must both leave the backup linked. */
    CHECK(keel_fs_os_replace_checked(fs, "live", snapshot, "edit", "tampered") == KEEL_IO_WOULD_BLOCK);
    CHECK(keel_fs_os_write_atomic(fs, "live", "concurrent") == KEEL_IO_OK);
    CHECK(!keel_pal_fs_stat(parent, "live", &current));
    CHECK(keel_fs_os_replace_checked(fs, "live", snapshot, "edit", "original") == KEEL_IO_WOULD_BLOCK);
    keel_pal_fs_info concurrent;
    CHECK(!keel_pal_fs_stat(parent, "live", &concurrent) && current.inode == concurrent.inode);
    CHECK(keel_fs_os_remove(fs, "live") == KEEL_IO_OK);

    CHECK(keel_fs_os_replace_checked(fs, "live", snapshot, "edit", "original") == KEEL_IO_OK);
    CHECK(!keel_pal_fs_stat(parent, "live", &current) && current.inode == original.inode);
    CHECK(keel_fs_os_replace_checked(fs, "live", snapshot, "original", "original") == KEEL_IO_OK);
    keel_fs_os_snapshot_drop(snapshot);
    CHECK(keel_fs_os_remove(fs, "live") == KEEL_IO_OK);
    keel_pal_fs_close(parent);
    keel_fs_os_destroy(fs);
    CHECK(RemoveDirectoryA(root));
    return 0;
}
