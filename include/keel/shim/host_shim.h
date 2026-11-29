#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Handles are signed so every failure can be reported as a negative value.
 * Buffer lengths are fixed-width; successful transfers may be partial, and
 * reads report EOF as zero. Strings are NUL-terminated UTF-8. */

void keel_host_last_error(char* buf, size_t cap);

enum {
    KEEL_HOST_OPEN_READ = 1u << 0,
    KEEL_HOST_OPEN_WRITE = 1u << 1,
    KEEL_HOST_OPEN_CREATE = 1u << 2,
    KEEL_HOST_OPEN_TRUNCATE = 1u << 3,
    KEEL_HOST_OPEN_APPEND = 1u << 4,
    KEEL_HOST_OPEN_EXCLUSIVE = 1u << 5,
};

typedef struct {
    uint64_t size;
    int64_t mtime_ns;
    int64_t ctime_ns;
    int64_t is_dir;
    int64_t is_file;
    int64_t is_symlink;
} keel_host_stat_t;

int64_t keel_host_open(const char* path, uint64_t flags, uint64_t mode);
int64_t keel_host_read(int64_t handle, void* buf, uint64_t len);
int64_t keel_host_write(int64_t handle, const void* buf, uint64_t len);
int64_t keel_host_close(int64_t handle);
/* Uses lstat semantics so a symbolic link is reported as a link, not a target. */
int64_t keel_host_stat(const char* path, keel_host_stat_t* out);
/* Follows symlinks and returns 1 for an executable regular file, 0 otherwise. */
int64_t keel_host_is_executable(const char* path);
/* Also reports the POSIX device and inode. Unavailable identities are zero. */
int64_t keel_host_stat_with_identity(const char* path, keel_host_stat_t* out,
                                     uint64_t* device, uint64_t* inode);
/* Writes the resolved path and length excluding the terminator. */
int64_t keel_host_realpath(const char* path, char* buf, uint64_t cap, uint64_t* out_len);
/* Resolves an open regular file handle to a path without consuming the handle. */
int64_t keel_host_file_path(int64_t handle, char* buf, uint64_t cap, uint64_t* out_len);

int64_t keel_host_opendir(const char* path);
/* Returns 1 for an entry, 0 at EOF, and -1 on an error. Dot entries are skipped. */
int64_t keel_host_readdir_next(int64_t dir, char* name, uint64_t cap, uint64_t* out_len);
int64_t keel_host_closedir(int64_t dir);
int64_t keel_host_mkdir_p(const char* path);
/* Copies one regular file or symbolic link. Fails when the destination exists. */
int64_t keel_host_copy_file(const char* from, const char* to);
int64_t keel_host_rename(const char* from, const char* to);
int64_t keel_host_unlink(const char* path);
int64_t keel_host_rmdir(const char* path);

#define KEEL_HOST_INHERIT_FD ((int64_t)-1)

typedef struct {
    const char* const* argv;
    const char* const* envp;
    const char* cwd;
    int64_t stdin_fd;
    int64_t stdout_fd;
    int64_t stderr_fd;
} keel_host_spawn_opts_t;

/* Both ends are close-on-exec and caller-owned. */
int64_t keel_host_pipe(int64_t* read_fd, int64_t* write_fd);
/* Returns a process handle or a negative error. NULL envp/cwd inherit the
 * parent values; each stdio field is either KEEL_HOST_INHERIT_FD or a live
 * handle. On Windows, an inherited standard handle that is absent remains
 * absent in the child. Redirection handles remain owned by the caller. */
int64_t keel_host_spawn(const keel_host_spawn_opts_t* opts);
/* Waits for and consumes the process handle. */
int64_t keel_host_wait(int64_t process, int64_t* exit_code);
/* Run with inherited stdio and environment. overrides is a NULL-terminated
 * list of KEY=value strings, or NULL. Returns a nonnegative exit status, or
 * -1 on a spawn or wait failure (including termination by signal). */
int64_t kovar_process_run(const char* const* argv, const char* const* overrides, const char* cwd);
/* Runs with inherited environment plus overrides and a caller-owned stdout handle. */
int64_t keel_host_run_with_stdout(const char* const* argv, const char* const* overrides,
                                  const char* cwd, int64_t stdout_fd);
/* As above, inheriting stdio and reporting signal exits as 128 + signal. */
int64_t keel_host_run_command(const char* const* argv, const char* const* overrides);

/* Returns 1 when found, 0 when unset, and -1 on an error. A found value is
 * copied with its length excluding the terminator. */
int64_t keel_host_getenv(const char* name, char* buf, uint64_t cap, uint64_t* out_len);
int64_t keel_host_getcwd(char* buf, uint64_t cap, uint64_t* out_len);
/* Copies the scratch root, returning its UTF-8 length or -1 on error. An empty
 * path selects the per-user default. Unix verifies ownership of its parent. */
int64_t keel_host_scratch_root(const char* path, char* buf, uint64_t cap);
int64_t keel_host_stdin_fd(void);
int64_t keel_host_stdout_fd(void);
int64_t keel_host_stderr_fd(void);
uint64_t keel_host_monotonic_ns(void);
/* Returns 1 for a terminal, 0 otherwise, and -1 on an error. */
int64_t keel_host_isatty(int64_t handle);

const char* keel_host_executable_suffix(void);
const char* keel_host_os(void);
const char* keel_host_arch(void);

/* Build defaults used by the Stage-1 installation and linker recipes. */
const char* keel_host_configured_source_root(void);
const char* keel_host_configured_runtime_dir(void);
const char* keel_host_configured_macos_sdk(void);
int64_t keel_host_uses_debug_crt(void);

/* Legacy pointer-sized scalar helpers bind the target width on the compiler
 * thread. The setter returns the previous width so callers can restore it. */
int64_t keel_host_pointer_width(void);
int64_t keel_host_set_pointer_width(int64_t width);

/* Returns the thread's selected CLI I/O profile (empty if unset). The name
 * has static storage. If supplied, generation tracks successful selections. */
const char* keel_host_cli_io_profile(uint64_t* generation);
int64_t keel_host_set_io_profile(const char* profile);

/* A caller-owned lookup view borrowed for the duration of Stage-1 analysis.
 * The callback returns NULL for a missing source or a borrowed UTF-8 string
 * for a present source, including an empty file. */
typedef const char* (*keel_host_overlay_find_fn)(const void* context, const char* path);
typedef struct {
    const void* context;
    keel_host_overlay_find_fn find;
} keel_host_overlay_t;

int64_t keel_host_overlay_has(int64_t handle, const char* path);
const char* keel_host_overlay_read(int64_t handle, const char* path);

#ifdef __cplusplus
}
#endif
