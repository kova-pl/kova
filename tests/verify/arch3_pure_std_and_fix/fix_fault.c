/* Fail one parent sync after a source replacement, never the staged file sync. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#ifdef __APPLE__
static int test_fsync(int fd)
#else
int fsync(int fd)
#endif
{
    const char *root = getenv("FIX_TEST_DIR");
    struct stat dir, actual;
    if (!getenv("FIX_TEST_SWAP") && root && !fstat(fd, &actual) && S_ISDIR(actual.st_mode) && !stat(root, &dir) &&
        actual.st_dev == dir.st_dev && actual.st_ino == dir.st_ino) {
        int flag = openat(fd, "injected", O_CREAT | O_EXCL | O_WRONLY, 0600);
        if (flag >= 0) {
            close(flag);
            errno = EIO;
            return -1;
        }
    }
#ifdef __APPLE__
    return fsync(fd);
#else
    int (*next)(int) = dlsym(RTLD_NEXT, "fsync");
    return next(fd);
#endif
}

#ifdef __APPLE__
__attribute__((used, section("__DATA,__interpose")))
static struct { int (*replacement)(int); int (*original)(int); } hook = {test_fsync, fsync};
#endif

#ifdef __APPLE__
/* Race the exact exchange, after all preflight checks. For rollback the
 * first exchange is the successful publish of sample.kova. */
static int test_exchange(int parent, const char *stage, int dir, const char *target, unsigned flags) {
    static unsigned count;
    const char *swap = getenv("FIX_TEST_SWAP");
    if (swap && flags == RENAME_SWAP && !strcmp(target, "sample.kova") &&
        ++count == (unsigned)atoi(swap)) {
        if (renameat(dir, "editor-save", dir, target)) return -1;
    }
    return renameatx_np(parent, stage, dir, target, flags);
}
__attribute__((used, section("__DATA,__interpose")))
static struct { __typeof__(&renameatx_np) replacement, original; } swap_hook =
    {test_exchange, renameatx_np};
#endif
