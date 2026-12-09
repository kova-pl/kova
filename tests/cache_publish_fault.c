#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int renamed_header;

static int cache_renameat(int source, const char *from, int target, const char *to) {
    int result = renameat(source, from, target, to);
    char path[1024];
    if (result == 0 && fcntl(target, F_GETPATH, path) == 0 &&
        strstr(path, "/cas/v2/integrity/")) {
        renamed_header = target;
    }
    return result;
}

static int cache_fsync(int fd) {
    char path[1024];
    const char *fault = getenv("KOVA_TEST_PUBLISH_FAULT");
    if (fault && fcntl(fd, F_GETPATH, path) == 0 &&
        ((!strcmp(fault, "staged") && strstr(path, "/cas/v2/tmp/")) ||
         (!strcmp(fault, "directory") && fd == renamed_header))) {
        errno = EIO;
        return -1;
    }
    return fsync(fd);
}

#define INTERPOSE(replacement, original) \
    __attribute__((used, section("__DATA,__interpose"))) \
    static const void *const interpose_##original[2] = {replacement, original}

INTERPOSE(cache_renameat, renameat);
INTERPOSE(cache_fsync, fsync);
