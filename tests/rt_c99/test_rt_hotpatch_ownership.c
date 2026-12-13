#define _GNU_SOURCE
#include "keel/runtime/rt_hotpatch.h"
#include <assert.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

int main(void) {
    const char *path = "ownership.sock", *lock = "ownership.sock.lock";
    keel_dev_ctx_t owner, other;
    struct stat before, after;
    assert(keel_hp_init(&owner, path) == 0);
    assert(stat(path, &before) == 0);
    assert(keel_hp_init(&other, path) == -1);
    keel_hp_shutdown(&other, path);
#if defined(__linux__) && defined(__x86_64__)
    keel_hp_direct_slot_t slot = {0};
    keel_hp_export_sym_t exports[1] = {0};
    assert(keel_hp_direct_start(&slot, path, 0, exports) != 0);
#endif
    assert(stat(path, &after) == 0 && before.st_ino == after.st_ino);
    keel_hp_shutdown(&owner, path);
    assert(access(path, F_OK) != 0);
#if defined(__linux__) && defined(__x86_64__)
    assert(keel_hp_direct_start(&slot, path, 0, exports) == 0);
    assert(stat(path, &before) == 0);
    assert(keel_hp_init(&other, path) == -1);
    keel_hp_shutdown(&other, path);
    assert(stat(path, &after) == 0 && before.st_ino == after.st_ino);
    keel_hp_direct_stop();
#endif
    int file = open(path, O_CREAT | O_WRONLY, 0600);
    assert(file >= 0); close(file);
    assert(keel_hp_init(&other, path) == -1);
    int fd = open(lock, O_RDWR);
    assert(fd >= 0 && flock(fd, LOCK_EX | LOCK_NB) == 0);
    close(fd);
    assert(unlink(path) == 0);
    return 0;
}
