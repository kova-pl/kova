#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#include <assert.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#if defined(__APPLE__)
#include <sys/param.h>
static char staged_path[MAXPATHLEN];
#endif

int32_t keel_confined_fs_root(const char *path);
int32_t keel_confined_fs_create_file_atomic(int32_t root, const char *path,
                                           const uint8_t *data, int64_t count);

static const char destination[] = "published";
static const uint8_t payload[] = "synced contents";
static enum { PUBLISH, FAIL_SYNC, DESTINATION_TAKEN } scenario;
static int root;
static int sync_calls;
static int staged_fd;
static struct stat staged;

static void expect_empty_root(void) {
    int fd = openat(root, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    assert(fd >= 0);
    DIR *stream = fdopendir(fd);
    assert(stream != NULL);
    errno = 0;
    for (struct dirent *entry; (entry = readdir(stream)) != NULL;) {
        assert(strcmp(entry->d_name, ".") == 0 || strcmp(entry->d_name, "..") == 0);
    }
    assert(errno == 0);
    assert(closedir(stream) == 0);
}

// The runner redirects only the native backend's fsync calls here.
int dwu_072_observe_fsync(int fd) {
    ++sync_calls;
    staged_fd = fd;
    expect_empty_root();
    assert(fstat(fd, &staged) == 0);
    assert(S_ISREG(staged.st_mode));
    assert(staged.st_size == sizeof(payload) - 1);
#if defined(__linux__)
    assert(staged.st_nlink == 0);
#elif defined(__APPLE__)
    assert(fcntl(fd, F_GETPATH, staged_path) == 0);
#endif
    if (scenario == FAIL_SYNC) {
        errno = EIO;
        return -1;
    }
    if (scenario == DESTINATION_TAKEN)
        assert(symlinkat("competing-writer", root, destination) == 0);
    return fsync(fd);
}

static int create_file(void) {
    sync_calls = 0;
    int status = keel_confined_fs_create_file_atomic(root, destination, payload,
                                                    sizeof(payload) - 1);
    int error = errno;
    assert(sync_calls == 1);
    assert(fcntl(staged_fd, F_GETFD) == -1 && errno == EBADF);
#if defined(__APPLE__)
    struct stat entry;
    assert(lstat(staged_path, &entry) == -1 && errno == ENOENT);
#endif
    errno = error;
    return status;
}

static void expect_published_inode(void) {
    int fd = openat(root, destination, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    assert(fd >= 0);
    struct stat published;
    assert(fstat(fd, &published) == 0);
    assert(S_ISREG(published.st_mode));
    assert(published.st_dev == staged.st_dev && published.st_ino == staged.st_ino);
    assert(published.st_nlink == 1);
    uint8_t received[sizeof(payload)];
    assert(read(fd, received, sizeof(received)) == sizeof(payload) - 1);
    assert(memcmp(received, payload, sizeof(payload) - 1) == 0);
    assert(close(fd) == 0);
}

int main(int argc, char **argv) {
    assert(argc == 2);
    root = keel_confined_fs_root(argv[1]);
    assert(root >= 0);

    scenario = PUBLISH;
    assert(create_file() == 0);
    expect_published_inode();
    assert(unlinkat(root, destination, 0) == 0);

    scenario = FAIL_SYNC;
    assert(create_file() == -1 && errno == EIO);
    expect_empty_root();

    scenario = DESTINATION_TAKEN;
    assert(create_file() == -1 && (errno == EEXIST || errno == ELOOP));
    char target[sizeof("competing-writer")];
    assert(readlinkat(root, destination, target, sizeof(target)) == sizeof(target) - 1);
    assert(memcmp(target, "competing-writer", sizeof(target) - 1) == 0);
    assert(unlinkat(root, destination, 0) == 0);
    expect_empty_root();

    assert(close(root) == 0);
    puts("dwu-072 native staging PASS");
}
