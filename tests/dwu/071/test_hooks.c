#define _POSIX_C_SOURCE 200809L
#define _DARWIN_C_SOURCE

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

static int fixture_path(char *out, size_t capacity, const char *root,
                        const char *relative) {
    if (!root || !relative || relative[0] == '\0' || relative[0] == '/')
        return EINVAL;
    size_t root_length = strlen(root);
    size_t relative_length = strlen(relative);
    if (root_length == 0 || root_length + relative_length + 2 > capacity)
        return ENAMETOOLONG;
    for (size_t index = 0; index < relative_length;) {
        size_t start = index;
        while (index < relative_length && relative[index] != '/') ++index;
        size_t length = index - start;
        if (length == 0 ||
            (length == 2 && relative[start] == '.' && relative[start + 1] == '.'))
            return EINVAL;
        if (index < relative_length) ++index;
    }
    memcpy(out, root, root_length);
    if (root[root_length - 1] != '/') out[root_length++] = '/';
    memcpy(out + root_length, relative, relative_length + 1);
    return 0;
}

int64_t dwu071_root_entry_count(const char *root) {
    DIR *stream = opendir(root);
    if (!stream) return -(int64_t)errno;
    int64_t count = 0;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(stream);
        if (!entry) {
            int error = errno;
            closedir(stream);
            return error ? -(int64_t)error : count;
        }
        if (entry->d_name[0] == '.' &&
            (entry->d_name[1] == '\0' ||
             (entry->d_name[1] == '.' && entry->d_name[2] == '\0')))
            continue;
        ++count;
    }
}

int32_t dwu071_mkdir_all(const char *root, const char *relative) {
    char path[PATH_MAX];
    int error = fixture_path(path, sizeof(path), root, relative);
    if (error != 0) return -error;

    size_t root_length = strlen(root);
    char *cursor = path + root_length + (root[root_length - 1] == '/' ? 0 : 1);
    while (*cursor) {
        char *slash = strchr(cursor, '/');
        if (slash) *slash = '\0';
        if (mkdir(path, 0700) < 0 && errno != EEXIST) {
            error = errno;
            if (slash) *slash = '/';
            return -error;
        }
        if (!slash) break;
        *slash = '/';
        cursor = slash + 1;
    }
    return 0;
}

int32_t dwu071_write_file(const char *root, const char *relative,
                          const char *text) {
    char path[PATH_MAX];
    int error = fixture_path(path, sizeof(path), root, relative);
    if (error != 0) return -error;
    if (!text) return -EINVAL;

    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NOFOLLOW,
                  0600);
    if (fd < 0) return -errno;
    size_t length = strlen(text);
    size_t written = 0;
    while (written < length) {
        ssize_t result = write(fd, text + written, length - written);
        if (result < 0) {
            if (errno == EINTR) continue;
            error = errno;
            close(fd);
            return -error;
        }
        written += (size_t)result;
    }
    if (close(fd) < 0) return -errno;
    return 0;
}

int32_t dwu071_mode(const char *root, const char *relative) {
    char path[PATH_MAX];
    int error = fixture_path(path, sizeof(path), root, relative);
    if (error != 0) return -error;
    struct stat info;
    if (stat(path, &info) < 0) return -errno;
    return (int32_t)(info.st_mode & 0777);
}

uint32_t dwu071_set_umask(uint32_t mask) {
    return (uint32_t)umask((mode_t)mask);
}
