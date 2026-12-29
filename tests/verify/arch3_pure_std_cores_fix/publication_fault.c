/* Keep a writer open across the exchange. The validator closes its read
 * descriptor after the final stat, just before the old unlink window. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int same_file(struct stat a, struct stat b) {
    return a.st_dev == b.st_dev && a.st_ino == b.st_ino;
}

#ifdef __APPLE__
static int test_close(int fd)
#else
int close(int fd)
#endif
{
    static int writer = -1, done;
    const char *path = getenv("FIX_SOURCE");
    struct stat held, current, closing;
    // The nested check process inherits the environment but not our writer.
    if (!done && path && !getenv("FIX_READ_ERROR") && getppid() == atoi(getenv("FIX_PARENT")) &&
        !stat(path, &current) && !fstat(fd, &closing)) {
        if (writer < 0) writer = atoi(getenv("FIX_WRITER"));
        if (!fstat(writer, &held) && !same_file(held, current)) {
            if (getenv("FIX_ROLLBACK") && writer == atoi(getenv("FIX_WRITER"))) {
                /* Open the published inode before the batch rolls back. */
                writer = open(path, O_WRONLY);
                if (writer < 0) _exit(91);
            } else if (same_file(held, closing)) {
                const char edit[] = "// late descriptor write\n";
                done = 1;
                if (ftruncate(writer, 0) || pwrite(writer, edit, sizeof(edit)-1, 0) != sizeof(edit)-1)
                    _exit(92);
            }
        }
    }
#ifdef __APPLE__
    return close(fd);
#else
    int (*next)(int) = dlsym(RTLD_NEXT, "close");
    return next(fd);
#endif
}

#ifdef __APPLE__
__attribute__((used, section("__DATA,__interpose")))
static struct { __typeof__(&close) replacement, original; } close_hook = {test_close, close};
#endif

/* Fail exactly one read, once the source path has switched inodes. */
#ifdef __APPLE__
static ssize_t test_pread(int fd, void *buf, size_t size, off_t offset)
#else
ssize_t pread(int fd, void *buf, size_t size, off_t offset)
#endif
{
    static int injected;
    const char *which = getenv("FIX_READ_ERROR");
    struct stat held, current, reading;
    if (!injected && which && getppid() == atoi(getenv("FIX_PARENT")) &&
        !fstat(atoi(getenv("FIX_WRITER")), &held) && !stat(getenv("FIX_SOURCE"), &current) &&
        !same_file(held, current) && !fstat(fd, &reading) &&
        same_file(reading, !strcmp(which, "live") ? current : held)) {
        injected = 1;
        int marker = open(getenv("FIX_MARKER"), O_CREAT | O_EXCL | O_WRONLY, 0600);
        if (marker < 0) _exit(93);
        close(marker);
        errno = EIO;
        return -1;
    }
#ifdef __APPLE__
    return pread(fd, buf, size, offset);
#else
    ssize_t (*next)(int, void *, size_t, off_t) = dlsym(RTLD_NEXT, "pread");
    return next(fd, buf, size, offset);
#endif
}

#ifdef __APPLE__
__attribute__((used, section("__DATA,__interpose")))
static struct { __typeof__(&pread) replacement, original; } read_hook = {test_pread, pread};
#endif
