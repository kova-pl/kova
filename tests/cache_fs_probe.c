#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>

static int renamed_cas_parent;

static int cache_renameat(int source, const char *from, int target, const char *to) {
    int result = renameat(source, from, target, to);
    char path[1024];
    if (result == 0 && fcntl(target, F_GETPATH, path) == 0 &&
        strstr(path, "/cas/") && !strstr(path, "/cas/v2")) {
        renamed_cas_parent = target;
    }
    return result;
}

static int cache_fsync(int fd) {
    char path[1024];
    const char *fault = getenv("KOVA_TEST_PUBLISH_FAULT");
    const char *blocked_parent = getenv("KOVA_TEST_BLOCKED_PARENT");
    if (fault && fcntl(fd, F_GETPATH, path) == 0 &&
        ((!strcmp(fault, "staged") && strstr(path, "/cas/v2/tmp/")) ||
         (!strcmp(fault, "directory") && fd == renamed_cas_parent))) {
        errno = EIO;
        return -1;
    }
    if (blocked_parent && fcntl(fd, F_GETPATH, path) == 0 && !strcmp(path, blocked_parent)) {
        errno = EIO;
        return -1;
    }
    return fsync(fd);
}

static int cache_fstatvfs(int fd, struct statvfs *info) {
    int result = fstatvfs(fd, info);
    if (result == 0 && getenv("KOVA_TEST_NO_SPACE_RECLAIMED")) info->f_bavail = 0;
    return result;
}

static int cache_futimens(int fd, const struct timespec times[2]) {
    const char *log = getenv("KOVA_TEST_TOUCH_LOG");
    if (log) {
        int trace = open(log, O_WRONLY | O_CREAT | O_APPEND, 0600);
        if (trace >= 0) {
            (void)write(trace, "touch\n", 6);
            close(trace);
        }
        // Keep the first refresher in its critical section while hits race.
        usleep(100000);
    }
    return futimens(fd, times);
}

#define INTERPOSE(replacement, original) \
    __attribute__((used, section("__DATA,__interpose"))) \
    static const void *const interpose_##original[2] = {replacement, original}

INTERPOSE(cache_renameat, renameat);
INTERPOSE(cache_fsync, fsync);
INTERPOSE(cache_fstatvfs, fstatvfs);
INTERPOSE(cache_futimens, futimens);
