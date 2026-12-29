/* Fail one parent sync after a source replacement, never the staged file sync. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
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
    if (root && !fstat(fd, &actual) && S_ISDIR(actual.st_mode) && !stat(root, &dir) &&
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
