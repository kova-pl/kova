/* Fail one staged-to-final rename without interfering with backup or rollback. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifdef __APPLE__
static int inject_renameat(int from_fd, const char *from, int to_fd, const char *to)
#else
int renameat(int from_fd, const char *from, int to_fd, const char *to)
#endif
{
    static int injected;
    const char *target = getenv("KOVA_TEST_FAIL_RENAME");
    const char *parent = getenv("KOVA_TEST_PARENT");
    if (!injected && target && parent && getppid() == atoi(parent) &&
        !strcmp(from, target) && !strcmp(to, target)) {
        injected = 1;
        int marker = open(getenv("KOVA_TEST_MARKER"), O_WRONLY | O_CREAT | O_EXCL, 0600);
        if (marker < 0) _exit(91);
        close(marker);
        errno = EIO;
        return -1;
    }
#ifdef __APPLE__
    return renameat(from_fd, from, to_fd, to);
#else
    int (*next)(int, const char *, int, const char *) = dlsym(RTLD_NEXT, "renameat");
    return next(from_fd, from, to_fd, to);
#endif
}

#ifdef __APPLE__
__attribute__((used, section("__DATA,__interpose")))
static struct { __typeof__(&renameat) replacement, original; } hook = {inject_renameat, renameat};
#endif
