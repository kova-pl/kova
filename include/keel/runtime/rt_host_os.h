#ifndef KEEL_RUNTIME_RT_HOST_OS_H
#define KEEL_RUNTIME_RT_HOST_OS_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

const char *keel_rt_host_os(void);
const char *keel_rt_host_arch(void);
int keel_rt_host_errno(void);

const char *keel_rt_host_executable(void);
const char *keel_rt_host_stdout_path(void);
const char *keel_rt_host_realpath(const char *path);
int64_t keel_rt_host_file_stamp(const char *path);
int64_t keel_rt_host_file_size(const char *path);
int keel_rt_host_executable_access(const char *path);
int keel_rt_host_copy_executable(const char *source, const char *destination);
int keel_rt_host_seal_file(const char *path);

/* Directory cursor and entry kinds (stable across host platforms). */
enum {
    KEEL_HOST_ENTRY_OTHER = 1,
    KEEL_HOST_ENTRY_UNKNOWN = 2,
    KEEL_HOST_ENTRY_DIR = 4,
    KEEL_HOST_ENTRY_FILE = 8,
    KEEL_HOST_ENTRY_LINK = 10
};
int64_t keel_rt_host_dir_open(const char *path);
/* Return the runtime-owned entry name. kind_out receives a positive entry
 * kind, zero at EOF, or a negative value on error. */
const char *keel_rt_host_dir_next(int64_t directory, int64_t *kind_out);
void keel_rt_host_dir_close(int64_t directory);

int keel_rt_host_setenv(const char *key, const char *value);
int keel_rt_host_unsetenv(const char *key);
/* The environment vector is borrowed until the next environment mutation. */
uintptr_t keel_rt_host_environ(void);
/* Wait for an inherited-stdio child. Return its exit status, 128 + signal,
 * or -1 when the process could not be started or waited for. */
int64_t keel_rt_host_spawn(const char *path, const char *cwd, uintptr_t argv,
                           uintptr_t envp);

int64_t keel_rt_host_read(int fd, void *bytes, int64_t count);
int64_t keel_rt_host_write(int fd, const char *text, int64_t count);
void keel_rt_host_binary_stdio(void);

float keel_rt_host_strtof(const char *text);
double keel_rt_host_strtod(const char *text);
double keel_rt_host_scalbn(double value, int exponent);

#ifdef __cplusplus
}
#endif

#endif
