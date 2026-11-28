#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#include <assert.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "keel/runtime/rt_types.h"

#if defined(__linux__)
#include <linux/openat2.h>
#include <sys/syscall.h>
#endif

static bool fail_readdir;
static bool yielded_entry;
static bool occupy_rename;
static bool move_parent;

// Give many logical file handles a single real descriptor to test table capacity.
static FILE *shared_file;

void dwu066_begin_file_batch(void) {
    assert(!shared_file);
    shared_file = tmpfile();
    assert(shared_file);
}

void dwu066_end_file_batch(void) {
    assert(fclose(shared_file) == 0);
    shared_file = NULL;
}

int dwu066_close(int fd) {
    if (shared_file && fd == fileno(shared_file)) return 0;
    return close(fd);
}

int64_t dwu066_name_view(void) {
    static const char text[] = "prefix/long-file-name-that-exceeds-inline-storage/suffix";
    static keel_str_t view;
    bool ok;
    view = keel_str_slice(keel_str_from_static(text, sizeof(text) - 1),
                          sizeof("prefix/") - 1, sizeof(text) - sizeof("/suffix"), &ok);
    assert(ok && keel_str_len(view) > KEEL_STR_INLINE_CAP);
    assert(keel_str_data(&view)[keel_str_len(view)] == '/');
    return (int64_t)(intptr_t)&view;
}

int64_t dwu066_raw_name(void) {
    static const uint8_t bytes[] = "long-file-name-with-a-raw-\xff-byte";
    static keel_str_t name;
    bool ok = keel_str_try_value_copy(&name, bytes, sizeof(bytes) - 1, false);
    assert(ok);
    return (int64_t)(intptr_t)&name;
}

static int64_t handle_reallocations;

void *dwu066_realloc(void *storage, size_t size) {
    ++handle_reallocations;
    return realloc(storage, size);
}

int64_t dwu066_handle_reallocations(void) {
    return handle_reallocations;
}

static int dir_sync_error;

void dwu066_reject_next_dir_sync(int test_case) {
    const int errors[] = {EINVAL, ENOTSUP, EOPNOTSUPP, EROFS, EIO};
    assert(test_case >= 0 && (size_t)test_case < sizeof(errors) / sizeof(errors[0]));
    dir_sync_error = errors[test_case];
}

int dwu066_fsync(int fd) {
    if (!dir_sync_error) return fsync(fd);

    errno = dir_sync_error;
    dir_sync_error = 0;
    return -1;
}

static bool read_zero_size_fixture;

void dwu066_read_zero_size_fixture(void) {
    read_zero_size_fixture = true;
}

ssize_t dwu066_pread(int fd, void *data, size_t count, off_t offset) {
    if (!read_zero_size_fixture) return pread(fd, data, count, offset);

    read_zero_size_fixture = false;
    assert(count == 3 && offset == 2);
    memcpy(data, "234", count);
    return (ssize_t)count;
}

void dwu066_fail_next_readdir(void) {
    fail_readdir = true;
    yielded_entry = false;
}

struct dirent *dwu066_readdir(DIR *stream) {
    if (fail_readdir && yielded_entry) {
        fail_readdir = false;
        errno = EIO;
        return NULL;
    }
    struct dirent *entry = readdir(stream);
    if (entry && strcmp(entry->d_name, ".") != 0 && strcmp(entry->d_name, "..") != 0)
        yielded_entry = true;
    return entry;
}

void dwu066_occupy_next_rename(void) {
    occupy_rename = true;
}

void dwu066_move_next_open_parent(void) {
    move_parent = true;
}

static void move_open_parent(int root, const char *name) {
    if (!move_parent) return;
    move_parent = false;
    assert(strcmp(name, "move-dir/input") == 0);
    assert(renameat(root, "move-dir", root, "../outside/moved-dir") == 0);
}

static void occupy_destination(int dir, const char *name) {
    if (!occupy_rename) return;
    occupy_rename = false;
    int fd = openat(dir, name, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    assert(fd >= 0);
    assert(write(fd, "occupied", 8) == 8);
    assert(close(fd) == 0);
}

#if defined(__APPLE__)
int dwu066_openat(int root, const char *path, int flags, ...) {
    move_open_parent(root, path);
    if (shared_file && (flags & O_NONBLOCK)) return fileno(shared_file);
    if (!(flags & O_CREAT)) return openat(root, path, flags);
    va_list args;
    va_start(args, flags);
    int mode = va_arg(args, int);
    va_end(args);
    return openat(root, path, flags, mode);
}

int dwu066_renameatx_np(int from_dir, const char *from, int to_dir, const char *to, unsigned int flags) {
    occupy_destination(to_dir, to);
    return renameatx_np(from_dir, from, to_dir, to, flags);
}
#elif defined(__linux__)
long dwu066_syscall(long number, ...) {
    va_list args;
    va_start(args, number);
    int from_dir = va_arg(args, int);
    const char *from = va_arg(args, const char *);
    if (number == SYS_openat2) {
        const struct open_how *how = va_arg(args, const struct open_how *);
        size_t size = va_arg(args, size_t);
        va_end(args);
        if (!(how->flags & O_PATH)) move_open_parent(from_dir, from);
        if (shared_file && (how->flags & O_NONBLOCK)) return fileno(shared_file);
        return syscall(number, from_dir, from, how, size);
    }
    assert(number == SYS_renameat2);
    int to_dir = va_arg(args, int);
    const char *to = va_arg(args, const char *);
    int flags = va_arg(args, int);
    va_end(args);
    occupy_destination(to_dir, to);
    return syscall(number, from_dir, from, to_dir, to, flags);
}
#endif
