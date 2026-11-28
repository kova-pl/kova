#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#include <assert.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

int32_t keel_confined_fs_root(const char *path);
int32_t keel_confined_fs_create_file_atomic(int32_t root, const char *path,
                                           const uint8_t *data, int64_t count);

static const char destination[] = "published";
static const uint8_t payload[] = "synced contents";
static enum {
    PUBLISH,
    FAIL_SYNC,
    DESTINATION_TAKEN,
#if defined(__APPLE__)
    STAGE_REPLACED,
    STAGE_STILL_LINKED,
    STAGE_REUSED,
    STAGE_REUSED_FAIL_SYNC,
#endif
} scenario;
static int root;
static int sync_calls;
static int staged_fd;
static struct stat staged;

#if defined(__APPLE__)
static const char competing_contents[] = "competing stage";
static int staging_dir = -1;
static char staging_name[NAME_MAX + 1];
static bool stage_reused;
static struct stat competing_entry;

static void claim_staging_name(bool replace) {
    pid_t writer = fork();
    assert(writer >= 0);
    if (writer == 0) {
        if (replace) {
            struct stat original;
            assert(fstatat(staging_dir, staging_name, &original, AT_SYMLINK_NOFOLLOW) == 0);
            assert(S_ISREG(original.st_mode) && original.st_size == 0);
            assert(unlinkat(staging_dir, staging_name, 0) == 0);
        }
        int fd = openat(staging_dir, staging_name, O_WRONLY | O_CREAT | O_EXCL, 0600);
        assert(fd >= 0);
        assert(write(fd, competing_contents, sizeof(competing_contents)) == sizeof(competing_contents));
        assert(close(fd) == 0);
        _exit(0);
    }
    int status;
    assert(waitpid(writer, &status, 0) == writer);
    assert(WIFEXITED(status) && WEXITSTATUS(status) == 0);
    assert(fstatat(staging_dir, staging_name, &competing_entry, AT_SYMLINK_NOFOLLOW) == 0);
    stage_reused = true;
}

// Interpose on the backend's lookup so the replacement precedes its inode check.
int dwu_072_observe_fstatat(int dir, const char *name, struct stat *info, int flags) {
    if (strncmp(name, ".keel-stage-", sizeof(".keel-stage-") - 1) == 0) {
        assert(staging_dir == -1);
        staging_dir = dup(dir);
        assert(staging_dir >= 0);
        assert(strlcpy(staging_name, name, sizeof(staging_name)) < sizeof(staging_name));
        if (scenario == STAGE_REPLACED) claim_staging_name(true);
    }
    return fstatat(dir, name, info, flags);
}

// Exercise the post-unlink guard with an inode that still has a link.
int dwu_072_observe_unlinkat(int dir, const char *name, int flags) {
    if (scenario == STAGE_STILL_LINKED) {
        assert(staging_dir >= 0 && strcmp(name, staging_name) == 0);
        return 0;
    }
    return unlinkat(dir, name, flags);
}

static void check_staging_entry(void) {
    assert(staging_dir >= 0);
    if (stage_reused) {
        int fd = openat(staging_dir, staging_name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
        assert(fd >= 0);
        struct stat found;
        assert(fstat(fd, &found) == 0 && S_ISREG(found.st_mode));
        assert(found.st_dev == competing_entry.st_dev && found.st_ino == competing_entry.st_ino);
        char received[sizeof(competing_contents)];
        assert(read(fd, received, sizeof(received)) == sizeof(received));
        assert(memcmp(received, competing_contents, sizeof(received)) == 0);
        assert(close(fd) == 0);
        assert(unlinkat(staging_dir, staging_name, 0) == 0);
    } else if (scenario == STAGE_STILL_LINKED) {
        struct stat entry;
        assert(fstatat(staging_dir, staging_name, &entry, AT_SYMLINK_NOFOLLOW) == 0);
        assert(S_ISREG(entry.st_mode) && entry.st_size == 0 && entry.st_nlink == 1);
        assert(unlinkat(staging_dir, staging_name, 0) == 0);
    } else {
        struct stat entry;
        assert(fstatat(staging_dir, staging_name, &entry, AT_SYMLINK_NOFOLLOW) == -1 && errno == ENOENT);
    }
    assert(close(staging_dir) == 0);
    staging_dir = -1;
    stage_reused = false;
}
#endif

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
    assert(staged.st_nlink == 0);
    bool fail_sync = scenario == FAIL_SYNC;
#if defined(__APPLE__)
    if (scenario == STAGE_REUSED || scenario == STAGE_REUSED_FAIL_SYNC)
        claim_staging_name(false);
    fail_sync = fail_sync || scenario == STAGE_REUSED_FAIL_SYNC;
#endif
    if (fail_sync) {
        errno = EIO;
        return -1;
    }
    if (scenario == DESTINATION_TAKEN)
        assert(symlinkat("competing-writer", root, destination) == 0);
    return fsync(fd);
}

static int create_file(int expected_sync_calls) {
    sync_calls = 0;
    int status = keel_confined_fs_create_file_atomic(root, destination, payload,
                                                    sizeof(payload) - 1);
    int error = errno;
    assert(sync_calls == expected_sync_calls);
    if (sync_calls != 0) assert(fcntl(staged_fd, F_GETFD) == -1 && errno == EBADF);
#if defined(__APPLE__)
    check_staging_entry();
#endif
    errno = error;
    return status;
}

static void expect_published_file(void) {
    int fd = openat(root, destination, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    assert(fd >= 0);
    struct stat published;
    assert(fstat(fd, &published) == 0);
    assert(S_ISREG(published.st_mode));
    assert(published.st_dev == staged.st_dev);
#if defined(__linux__)
    assert(published.st_ino == staged.st_ino);
#elif defined(__APPLE__)
    assert(published.st_ino != staged.st_ino);
#endif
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
    assert(create_file(1) == 0);
    expect_published_file();
    assert(unlinkat(root, destination, 0) == 0);

    scenario = FAIL_SYNC;
    assert(create_file(1) == -1 && errno == EIO);
    expect_empty_root();

    scenario = DESTINATION_TAKEN;
    assert(create_file(1) == -1 && (errno == EEXIST || errno == ELOOP));
    char target[sizeof("competing-writer")];
    assert(readlinkat(root, destination, target, sizeof(target)) == sizeof(target) - 1);
    assert(memcmp(target, "competing-writer", sizeof(target) - 1) == 0);
    assert(unlinkat(root, destination, 0) == 0);
    expect_empty_root();

#if defined(__APPLE__)
    scenario = STAGE_REPLACED;
    assert(create_file(0) == -1 && errno == ESTALE);
    expect_empty_root();

    scenario = STAGE_STILL_LINKED;
    assert(create_file(0) == -1 && errno == ESTALE);
    expect_empty_root();

    scenario = STAGE_REUSED;
    assert(create_file(1) == 0);
    expect_published_file();
    assert(unlinkat(root, destination, 0) == 0);

    scenario = STAGE_REUSED_FAIL_SYNC;
    assert(create_file(1) == -1 && errno == EIO);
    expect_empty_root();
#endif

    assert(close(root) == 0);
    puts("dwu-072 native staging PASS");
}
