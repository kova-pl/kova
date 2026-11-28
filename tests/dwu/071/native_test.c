#define _POSIX_C_SOURCE 200809L
#define _DARWIN_C_SOURCE

#include <assert.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>

#if defined(__linux__)
#include <sys/mount.h>
#endif

int64_t keel_atomic_temp_root_open(const char *path, int64_t length);
void keel_atomic_temp_root_close(int64_t fd);
int64_t keel_atomic_temp_file_create(int64_t root, const char *name, int64_t length);
int64_t keel_atomic_temp_file_write(int64_t handle, const uint8_t *data, int64_t count);
int32_t keel_atomic_temp_file_commit(int64_t handle);
int32_t keel_atomic_temp_file_abort(int64_t handle);
int64_t keel_atomic_temp_dir_create(int64_t root, const char *prefix, int64_t length);
int64_t keel_atomic_temp_dir_read_name(int64_t handle, uint8_t *out, int64_t capacity);
int32_t keel_atomic_temp_dir_close(int64_t handle);
int64_t keel_atomic_temp_live_handles(void);
void keel_atomic_temp_test_created_directory_stat_error(int (*hook)(void));
void keel_atomic_temp_test_before_temp_publish(void (*hook)(int, const char *));
int64_t dwu071_root_entry_count(const char *path);

static int64_t staged_file;
static int64_t temporary_dir;
static pthread_t worker;
static int worker_pipe[2];
static const char *exit_root;
static char occupied_name[256];
static int occupied_fd;
static unsigned created_stat_calls_until_failure;

static void occupy_temp_name(int root, const char *name) {
    assert(strlen(name) < sizeof(occupied_name));
    strcpy(occupied_name, name);
    assert(mkdirat(root, name, 0700) == 0);
    occupied_fd = openat(root, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    assert(occupied_fd >= 0);
}

static void test_temp_publication_collision(const char *path) {
    int64_t root = keel_atomic_temp_root_open(path, (int64_t)strlen(path));
    assert(root > 0);
    keel_atomic_temp_test_before_temp_publish(occupy_temp_name);
    int64_t directory = keel_atomic_temp_dir_create(root, "collision", 9);
    assert(directory > 0);

    uint8_t name[256] = {0};
    assert(keel_atomic_temp_dir_read_name(directory, name, sizeof(name) - 1) > 0);
    assert(strcmp((const char *)name, occupied_name) != 0);
    assert(keel_atomic_temp_dir_close(directory) == 0);

    struct stat original;
    struct stat current;
    assert(fstat(occupied_fd, &original) == 0);
    assert(fstatat((int)root, occupied_name, &current, AT_SYMLINK_NOFOLLOW) == 0);
    assert(current.st_dev == original.st_dev && current.st_ino == original.st_ino);
    assert(close(occupied_fd) == 0);
    assert(unlinkat((int)root, occupied_name, AT_REMOVEDIR) == 0);
    assert(dwu071_root_entry_count(path) == 0);
    keel_atomic_temp_root_close(root);
}

static void test_staging_workspace(const char *path, int commit) {
    int64_t root = keel_atomic_temp_root_open(path, (int64_t)strlen(path));
    assert(root > 0);
    int64_t file = keel_atomic_temp_file_create(root, "destination", 11);
    assert(file > 0);
    assert(keel_atomic_temp_file_write(file, (const uint8_t *)"staged", 6) == 6);

    DIR *scan = opendir(path);
    assert(scan);
    char workspace[256] = {0};
    for (struct dirent *entry; (entry = readdir(scan)) != NULL;) {
        if (strncmp(entry->d_name, ".keel-atomic-", 13) != 0) continue;
        assert(workspace[0] == '\0');
        assert(strlen(entry->d_name) < sizeof(workspace));
        strcpy(workspace, entry->d_name);
    }
    assert(closedir(scan) == 0);
    assert(workspace[0] != '\0');
    struct stat info;
    assert(fstatat((int)root, workspace, &info, AT_SYMLINK_NOFOLLOW) == 0);
    assert(S_ISDIR(info.st_mode) && (info.st_mode & 0777) == 0700);

    // A rename in the outer namespace does not retarget the held directory.
    assert(renameat((int)root, workspace, (int)root, "moved-workspace") == 0);
    assert(mkdirat((int)root, workspace, 0700) == 0);
    if (commit) {
        assert(keel_atomic_temp_file_commit(file) == 0);
        int published = openat((int)root, "destination", O_RDONLY | O_NOFOLLOW);
        assert(published >= 0);
        char bytes[7] = {0};
        assert(read(published, bytes, sizeof(bytes)) == 6);
        assert(strcmp(bytes, "staged") == 0);
        assert(close(published) == 0);
        assert(unlinkat((int)root, "destination", 0) == 0);
    } else {
        assert(keel_atomic_temp_file_abort(file) == 0);
        assert(fstatat((int)root, "destination", &info, AT_SYMLINK_NOFOLLOW) < 0);
        assert(errno == ENOENT);
    }
    assert(unlinkat((int)root, workspace, AT_REMOVEDIR) == 0);
    assert(unlinkat((int)root, "moved-workspace", AT_REMOVEDIR) == 0);
    keel_atomic_temp_root_close(root);
}

static int inject_created_stat_error(void) {
    assert(created_stat_calls_until_failure > 0);
    return --created_stat_calls_until_failure == 0 ? EIO : 0;
}

static void test_created_directory_stat_failure(const char *path, int temp_dir,
                                                unsigned failing_call) {
    int64_t root = keel_atomic_temp_root_open(path, (int64_t)strlen(path));
    assert(root > 0);

    created_stat_calls_until_failure = failing_call;
    keel_atomic_temp_test_created_directory_stat_error(inject_created_stat_error);
    int64_t result = temp_dir
        ? keel_atomic_temp_dir_create(root, "stat-failure", 12)
        : keel_atomic_temp_file_create(root, "destination", 11);
    keel_atomic_temp_test_created_directory_stat_error(NULL);
    assert(created_stat_calls_until_failure == 0);
    assert(result == -EIO);
    assert(dwu071_root_entry_count(path) == 0);
    assert(keel_atomic_temp_live_handles() == 0);
    keel_atomic_temp_root_close(root);
}

struct descriptor_limit {
    int held[32];
    size_t count;
    struct rlimit original;
};

static void limit_descriptors(struct descriptor_limit *state, size_t available) {
    assert(getrlimit(RLIMIT_NOFILE, &state->original) == 0);
    struct rlimit limit = state->original;
    size_t capacity = sizeof(state->held) / sizeof(state->held[0]);
    if (limit.rlim_cur > capacity) limit.rlim_cur = capacity;
    assert(setrlimit(RLIMIT_NOFILE, &limit) == 0);

    state->count = 0;
    for (;;) {
        int fd = open("/dev/null", O_RDONLY | O_CLOEXEC);
        if (fd < 0) {
            assert(errno == EMFILE);
            break;
        }
        assert(state->count < capacity);
        state->held[state->count++] = fd;
    }
    assert(state->count >= available);
    for (size_t slot = 0; slot < available; ++slot)
        assert(close(state->held[--state->count]) == 0);
}

static void restore_descriptors(struct descriptor_limit *state) {
    while (state->count > 0) assert(close(state->held[--state->count]) == 0);
    assert(setrlimit(RLIMIT_NOFILE, &state->original) == 0);
}

static void test_descriptor_exhaustion(const char *path, int temp_dir, size_t available) {
    int64_t root = keel_atomic_temp_root_open(path, (int64_t)strlen(path));
    assert(root > 0);
    struct descriptor_limit descriptors;
    limit_descriptors(&descriptors, available);

    int64_t result = temp_dir
        ? keel_atomic_temp_dir_create(root, "exhausted", 9)
        : keel_atomic_temp_file_create(root, "destination", 11);
    restore_descriptors(&descriptors);
    assert(result == -EMFILE);

    assert(dwu071_root_entry_count(path) == 0);
    assert(keel_atomic_temp_live_handles() == 0);
    keel_atomic_temp_root_close(root);
}

static void test_cleanup_with_one_free_descriptor(const char *path) {
    int64_t root = keel_atomic_temp_root_open(path, (int64_t)strlen(path));
    assert(root > 0);
    int64_t directory = keel_atomic_temp_dir_create(root, "cleanup", 7);
    assert(directory > 0);
    uint8_t name[256] = {0};
    assert(keel_atomic_temp_dir_read_name(directory, name, sizeof(name) - 1) > 0);
    int dir_fd = openat((int)root, (const char *)name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    assert(dir_fd >= 0);
    int file = openat(dir_fd, "file", O_WRONLY | O_CREAT | O_EXCL, 0600);
    assert(file >= 0);
    assert(close(file) == 0);
    assert(symlinkat("file", dir_fd, "link") == 0);
    assert(close(dir_fd) == 0);

    struct descriptor_limit descriptors;
    limit_descriptors(&descriptors, 1);
    int32_t status = keel_atomic_temp_dir_close(directory);
    restore_descriptors(&descriptors);
    assert(status == 0);
    assert(dwu071_root_entry_count(path) == 0);
    assert(keel_atomic_temp_live_handles() == 0);
    keel_atomic_temp_root_close(root);
}

static void *close_after_exit_cleanup(void *argument) {
    (void)argument;
    char marker;
    assert(read(worker_pipe[0], &marker, 1) == 1);
    assert(keel_atomic_temp_file_write(staged_file, (const uint8_t *)"x", 1) == -EBADF);
    assert(keel_atomic_temp_dir_close(temporary_dir) == 0);
    assert(keel_atomic_temp_file_abort(staged_file) == 0);
    return NULL;
}

static void verify_exit_cleanup(void) {
    assert(keel_atomic_temp_live_handles() == 0);
    assert(dwu071_root_entry_count(exit_root) == 0);
    assert(write(worker_pipe[1], "!", 1) == 1);
    assert(pthread_join(worker, NULL) == 0);
    assert(close(worker_pipe[0]) == 0);
    assert(close(worker_pipe[1]) == 0);
}

static void test_exit_cleanup(const char *path) {
    int64_t root = keel_atomic_temp_root_open(path, (int64_t)strlen(path));
    assert(root > 0);
    staged_file = keel_atomic_temp_file_create(root, "destination", 11);
    assert(staged_file > 0);
    assert(keel_atomic_temp_file_write(staged_file, (const uint8_t *)"partial", 7) == 7);
    mode_t old_mask = umask(0777);
    temporary_dir = keel_atomic_temp_dir_create(root, "exit", 4);
    umask(old_mask);
    assert(temporary_dir > 0);
    keel_atomic_temp_root_close(root);
    assert(dwu071_root_entry_count(path) == 2);
    assert(pipe(worker_pipe) == 0);
    assert(pthread_create(&worker, NULL, close_after_exit_cleanup, NULL) == 0);
}

#if defined(__linux__)
static void test_bind_mount(const char *path, const char *outside, int regular_file,
                            int one_free_descriptor) {
    int64_t root = keel_atomic_temp_root_open(path, (int64_t)strlen(path));
    assert(root > 0);
    int64_t directory = keel_atomic_temp_dir_create(root, "bind", 4);
    assert(directory > 0);

    uint8_t name[256];
    int64_t length = keel_atomic_temp_dir_read_name(directory, name, sizeof(name) - 1);
    assert(length > 0);
    name[length] = '\0';
    char target[4096];
    int written = snprintf(target, sizeof(target), "%s/%s/mount", path, (char *)name);
    assert(written > 0 && (size_t)written < sizeof(target));

    char sentinel[4096];
    written = snprintf(sentinel, sizeof(sentinel), "%s/secret.txt", outside);
    assert(written > 0 && (size_t)written < sizeof(sentinel));
    const char *source = regular_file ? sentinel : outside;
    if (regular_file) {
        int fd = open(target, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        assert(fd >= 0);
        assert(close(fd) == 0);
    } else {
        assert(mkdir(target, 0700) == 0);
    }
    char link[4096];
    written = snprintf(link, sizeof(link), "%s/%s/link", path, (char *)name);
    assert(written > 0 && (size_t)written < sizeof(link));
    assert(symlink(sentinel, link) == 0);
    assert(mount(source, target, NULL, MS_BIND, NULL) == 0);

    struct stat source_info;
    struct stat target_info;
    assert(stat(source, &source_info) == 0);
    assert(fstat((int)root, &target_info) == 0);
    assert(source_info.st_dev == target_info.st_dev);
    struct descriptor_limit descriptors;
    if (one_free_descriptor) limit_descriptors(&descriptors, 1);
    int32_t status = keel_atomic_temp_dir_close(directory);
    if (one_free_descriptor) restore_descriptors(&descriptors);
    assert(umount(target) == 0);
    if (status != -EXDEV)
        fprintf(stderr, "closing a temp dir with a %s bind mount returned %d\n",
                regular_file ? "regular-file" : "directory", status);
    assert(status == -EXDEV);
    assert(lstat(link, &target_info) < 0 && errno == ENOENT);
    assert(unlinkat(AT_FDCWD, target, regular_file ? 0 : AT_REMOVEDIR) == 0);
    assert(unlinkat((int)root, (const char *)name, AT_REMOVEDIR) == 0);
    assert(dwu071_root_entry_count(outside) == 1);
    assert(keel_atomic_temp_live_handles() == 0);
    keel_atomic_temp_root_close(root);
}
#endif

int main(int argc, char **argv) {
#if defined(__linux__)
    if (argc == 4 && strcmp(argv[1], "--bind-mount") == 0) {
        test_bind_mount(argv[2], argv[3], 0, 0);
        test_bind_mount(argv[2], argv[3], 1, 0);
        test_bind_mount(argv[2], argv[3], 1, 1);
        return 0;
    }
#endif
    assert(argc == 2);
    // Registered first so this runs after the bridge's exit handler.
    exit_root = argv[1];
    assert(atexit(verify_exit_cleanup) == 0);
    test_staging_workspace(argv[1], 1);
    test_staging_workspace(argv[1], 0);
    test_temp_publication_collision(argv[1]);
    test_created_directory_stat_failure(argv[1], 0, 1);
    test_created_directory_stat_failure(argv[1], 1, 1);
    test_created_directory_stat_failure(argv[1], 1, 2);
    // One slot only duplicates the parent. Two also open the workspace.
    test_descriptor_exhaustion(argv[1], 0, 1);
    test_descriptor_exhaustion(argv[1], 0, 2);
    test_descriptor_exhaustion(argv[1], 1, 1);
    test_descriptor_exhaustion(argv[1], 1, 2);
    test_cleanup_with_one_free_descriptor(argv[1]);
    test_exit_cleanup(argv[1]);
    return 0;
}
