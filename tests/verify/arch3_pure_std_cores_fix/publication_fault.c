/* Keep a writer open across the exchange. The validator closes its read
 * descriptor after the final stat, just before the old unlink window. */
#define _GNU_SOURCE
#include <dlfcn.h>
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
    if (!done && path && getppid() == atoi(getenv("FIX_PARENT")) &&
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
