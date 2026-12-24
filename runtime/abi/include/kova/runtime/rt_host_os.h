#ifndef KEEL_RUNTIME_RT_HOST_OS_H
#define KEEL_RUNTIME_RT_HOST_OS_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

const char *keel_rt_host_os(void);
const char *keel_rt_host_arch(void);
const char *keel_rt_host_win_crt(void);
const char *keel_rt_host_build_directory(void);
int keel_rt_host_errno(void);

const char *keel_rt_host_executable(void);
#if defined(_WIN32)
/* Binary CRT descriptor authenticated against the main image, or -1. */
int keel_rt_host_open_image(void);
#endif
const char *keel_rt_host_stdout_path(void);
const char *keel_rt_host_realpath(const char *path);
/* Resolve an entry beneath a canonical parent without following its leaf.
 * Return an empty string if unavailable and set is_link for links or reparse points. */
const char *keel_rt_host_resolve_leaf(const char *path, int32_t *is_link);
int64_t keel_rt_host_file_stamp(const char *path);
int64_t keel_rt_host_file_size(const char *path);
/* Read an immutable file snapshot. On success, view receives the address and
 * size, and the result is 0 (buffered) or 1 (mapped). Release with the same
 * address, size and result. Errors are -1 (open), -2 (read), -3 (allocation)
 * and -4 (size limit exceeded). */
int32_t keel_rt_host_frozen_read(const char *path, int64_t limit,
                                 int64_t map_threshold, int64_t view[2]);
void keel_rt_host_frozen_release(int64_t address, int64_t size, int32_t mapped);
int keel_rt_host_executable_access(const char *path);
int keel_rt_host_copy_executable(const char *source, const char *destination);
int keel_rt_host_seal_file(const char *path);
int keel_rt_host_seal_cache_file(const char *path);
int keel_rt_host_copy_file_mode(const char *source, const char *destination);
int32_t keel_host_hard_link(const char *source, const char *destination);
int32_t keel_host_clonefile(const char *source, const char *destination, int32_t flags);
int32_t keel_host_file_fileno(int64_t file_handle);
int64_t keel_host_pwrite(int32_t fd, const uint8_t *bytes, size_t count, int64_t offset);
int32_t keel_host_fsync(int32_t fd);
/* Write the 32-byte digest to output and return output on success. */
uint8_t *keel_host_sha256(const uint8_t *data, uint32_t length, uint8_t *output);
/* The parent must exist. Zero denotes failure. */
int64_t keel_rt_host_lock_file(const char *path);
void keel_rt_host_unlock_file(int64_t lock);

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

/* Pinned POSIX directory descriptors are used by the obsd UDS transport. */
int keel_rt_host_dir_fd(int64_t directory);
void keel_rt_host_dir_rewind(int64_t directory);
/* Write device, inode, owner and mode to four consecutive 64-bit slots. */
int keel_rt_host_file_identity(const char *path, int fd, int follow, uint64_t fields[4]);

typedef struct {
    uint64_t device;
    uint64_t inode;
    int64_t size;
    int64_t mtime_ns;
    int64_t ctime_ns;
    uint32_t mode;
} keel_host_stat;

/* Read POSIX metadata without following symlinks. Return -1 on failure. */
int32_t keel_host_lstat_raw(const char *path, keel_host_stat *output);
uint32_t keel_rt_host_euid(void);

int keel_rt_host_socket_error(void);
int keel_rt_host_accept_retry(int error);
int keel_rt_host_unix_connect(const char *path, uint64_t deadline);
/* Bind and listen on an AF_UNIX stream socket (POSIX and Windows AF_UNIX). */
int keel_rt_host_unix_listen(const char *path);
/* Accept a client with peer-credential verification (getpeereid/SO_PEERCRED/SIO_AF_UNIX_GETPEERPID).
 * Returns fd >= 0, -2 on timeout/transient/rejected peer, or -1 on fatal error. */
int keel_rt_host_unix_accept(int listen_fd, int64_t timeout_ms);
int keel_rt_host_unix_transfer(int fd, void *data, int64_t length, int writing, uint64_t deadline);
int keel_rt_host_socket_pair(int32_t fds[2]);
int keel_rt_host_close(int fd);

int64_t keel_rt_host_get_pid(void);
int keel_rt_host_chdir(const char *path);
void keel_rt_host_set_args(int32_t argc, uintptr_t argv);
/* Spawn a detached daemon process with stdio redirected to the null device. */
int64_t keel_rt_host_spawn_daemon(const char *path, uintptr_t argv, uintptr_t envp);
void keel_rt_host_sleep_ms(int64_t ms);
void keel_rt_host_daemon_install_signals(void);
int keel_rt_host_daemon_stop_requested(void);
void keel_rt_host_daemon_set_in_server(int active);
int keel_rt_host_daemon_in_server(void);
/* Redirect stdout/stderr into capture descriptors state[2..3] while saving originals in state[0..1]. */
int keel_rt_host_stdio_capture_begin(int32_t state[4]);
int keel_rt_host_stdio_capture_end(int32_t state[4], int64_t sizes[2]);

int keel_rt_host_audit_open(int directory, const char *name);
int keel_rt_host_audit_write(const char *path, const char *record, int64_t length);
int keel_rt_host_unlink(const char *path);

/* Optional found flag distinguishes an empty value from an absent variable.
 * Windows returns immutable UTF-8 storage. POSIX borrows from getenv. */
const char *keel_rt_host_getenv(const char *key, int64_t *found);
int keel_rt_host_setenv(const char *key, const char *value);
int keel_rt_host_unsetenv(const char *key);
/* The environment vector is borrowed until the next environment mutation. */
uintptr_t keel_rt_host_environ(void);
/* Wait for an inherited-stdio child. Return its exit status, 128 + signal,
 * or -1 when the process could not be started or waited for. */
int64_t keel_rt_host_spawn(const char *path, const char *cwd, uintptr_t argv,
                           uintptr_t envp);
/* Same status contract, with child stdout and stderr discarded. */
int64_t keel_rt_host_spawn_quiet(const char *path, const char *cwd, uintptr_t argv,
                                 uintptr_t envp);
int64_t keel_rt_host_spawn_background(const char *path, uintptr_t argv, uintptr_t envp);

int64_t keel_rt_host_read(int fd, void *bytes, int64_t count);
int64_t keel_rt_host_write(int fd, const char *text, int64_t count);
void keel_rt_host_binary_stdio(void);

float keel_rt_host_strtof(const char *text);
double keel_rt_host_strtod(const char *text);
double keel_rt_host_scalbn(double value, int exponent);

int64_t keel_rt_host_cpu_count(void);
int64_t keel_rt_host_total_memory_bytes(void);
int64_t keel_rt_host_avail_memory_bytes(void);
uint64_t keel_rt_host_rss_bytes(void);
const char *keel_rt_abi_fingerprint(void);

#ifdef __cplusplus
}
#endif

#endif
