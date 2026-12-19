"""R22-01 POSIX daemon PAL length, PID, lock, and spawn descriptor tests."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PAL_SOURCE = ROOT / "runtime/native/rt_host_daemon_pal.c"


def find_c_compiler() -> str | None:
    for candidate in (os.environ.get("CC"), "cc", "clang", "gcc"):
        if candidate and shutil.which(candidate):
            return candidate
    return None


SPY_HARNESS = r"""
#define _GNU_SOURCE
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>
#ifdef __APPLE__
#include <libproc.h>
#endif

#ifdef TEST_NARROW_IO_LIMITS
#undef SSIZE_MAX
#define SSIZE_MAX 1024
#undef SIZE_MAX
#define SIZE_MAX 2048
#endif

static int recv_calls = 0;
static size_t last_recv_size = 0;
static int readlink_calls = 0;
static size_t last_readlink_size = 0;
static int kill_calls = 0;
static pid_t last_kill_pid = 0;
static int last_kill_sig = 0;
static int waitpid_calls = 0;
static pid_t last_waitpid_pid = 0;
static int spawn_calls = 0;
static int spawn_setflags_calls = 0;
static short last_spawn_flags = 0;

static int open_eintr_mask = 0;
static int open_call_index = 0;
static int open_log_count = 0;
static int open_flags_log[8];
static mode_t open_mode_log[8];

static void reset_open_spy(int eintr_mask) {
    open_eintr_mask = eintr_mask;
    open_call_index = 0;
    open_log_count = 0;
    memset(open_flags_log, 0, sizeof(open_flags_log));
    memset(open_mode_log, 0, sizeof(open_mode_log));
}

static int spy_open(const char *path, int flags, ...) {
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    int idx = open_call_index++;
    if (open_log_count < 8) {
        open_flags_log[open_log_count] = flags;
        open_mode_log[open_log_count] = mode;
        open_log_count++;
    }
    if (idx < 31 && (open_eintr_mask & (1 << idx))) {
        errno = EINTR;
        return -1;
    }
    return (flags & O_CREAT) ? open(path, flags, mode) : open(path, flags);
}

static ssize_t spy_recv(int fd, void *buf, size_t len, int flags) {
    (void)fd; (void)buf; (void)flags;
    recv_calls++;
    last_recv_size = len;
    return (ssize_t)len;
}

static ssize_t spy_readlink(const char *path, char *buf, size_t len) {
    (void)path; (void)buf;
    readlink_calls++;
    last_readlink_size = len;
    return (ssize_t)len;
}

static int spy_kill(pid_t pid, int sig) {
    kill_calls++;
    last_kill_pid = pid;
    last_kill_sig = sig;
    return 0;
}

static pid_t spy_waitpid(pid_t pid, int *status, int options) {
    (void)options;
    waitpid_calls++;
    last_waitpid_pid = pid;
    if (status) *status = 0;
    return pid;
}

static int spy_posix_spawnattr_setflags(posix_spawnattr_t *attr, short flags) {
    (void)attr;
    spawn_setflags_calls++;
    last_spawn_flags = flags;
    return 0;
}

static int spy_posix_spawn(
    pid_t *pid,
    const char *path,
    const posix_spawn_file_actions_t *actions,
    const posix_spawnattr_t *attr,
    char *const argv[],
    char *const envp[]
) {
    (void)path; (void)actions; (void)attr; (void)argv; (void)envp;
    spawn_calls++;
    if (pid) *pid = 4242;
    return 0;
}

#define open spy_open
#define recv spy_recv
#define readlink spy_readlink
#define kill spy_kill
#define waitpid spy_waitpid
#define posix_spawnattr_setflags spy_posix_spawnattr_setflags
#define posix_spawn spy_posix_spawn

#include "runtime/native/rt_host_daemon_pal.c"

#undef open
#undef recv
#undef readlink
#undef kill
#undef waitpid
#undef posix_spawnattr_setflags
#undef posix_spawn

static void test_io_sizes(void) {
    char buf[16] = {0};

    errno = 0;
    assert(kd_chunk(3, buf, -1) == -1);
    assert(errno == EINVAL);
    assert(recv_calls == 0);

    errno = 0;
    assert(kd_chunk(3, buf, INT64_MIN) == -1);
    assert(errno == EINVAL);
    assert(recv_calls == 0);

    errno = 0;
    assert(kd_chunk(3, NULL, 8) == -1);
    assert(errno == EINVAL);
    assert(recv_calls == 0);

    /* Zero-length operations preserve existing semantics. */
    assert(kd_chunk(3, buf, 0) == 0);
    assert(recv_calls == 1);
    assert(last_recv_size == 0);

    assert(kd_chunk(3, NULL, 0) == 0);
    assert(recv_calls == 2);
    assert(last_recv_size == 0);

    assert(kd_chunk(3, buf, 16) == 16);
    assert(recv_calls == 3);
    assert(last_recv_size == 16);

    errno = 0;
    assert(kova_pal_readlink("/tmp/link", buf, -1) == -1);
    assert(errno == EINVAL);
    assert(readlink_calls == 0);

    errno = 0;
    assert(kova_pal_readlink("/tmp/link", buf, INT64_MIN) == -1);
    assert(errno == EINVAL);
    assert(readlink_calls == 0);

    errno = 0;
    assert(kova_pal_readlink(NULL, buf, 8) == -1);
    assert(errno == EINVAL);
    assert(readlink_calls == 0);

    errno = 0;
    assert(kova_pal_readlink("/tmp/link", NULL, 8) == -1);
    assert(errno == EINVAL);
    assert(readlink_calls == 0);

    assert(kova_pal_readlink("/tmp/link", buf, 0) == 0);
    assert(readlink_calls == 1);
    assert(last_readlink_size == 0);

    assert(kova_pal_readlink("/tmp/link", buf, 12) == 12);
    assert(readlink_calls == 2);
    assert(last_readlink_size == 12);

#ifdef TEST_NARROW_IO_LIMITS
    int prev_recv = recv_calls;
    errno = 0;
    assert(kd_chunk(3, buf, (int64_t)SSIZE_MAX + 1) == -1);
    assert(errno == EINVAL);
    assert(recv_calls == prev_recv);

    errno = 0;
    assert(kd_chunk(3, buf, (int64_t)SIZE_MAX + 1) == -1);
    assert(errno == EINVAL);
    assert(recv_calls == prev_recv);

    int prev_readlink = readlink_calls;
    errno = 0;
    assert(kova_pal_readlink("/tmp/link", buf, (int64_t)SSIZE_MAX + 1) == -1);
    assert(errno == EINVAL);
    assert(readlink_calls == prev_readlink);

    errno = 0;
    assert(kova_pal_readlink("/tmp/link", buf, (int64_t)SIZE_MAX + 1) == -1);
    assert(errno == EINVAL);
    assert(readlink_calls == prev_readlink);
#endif
}

static void test_pid_validation(void) {
    int64_t invalid_pids[] = {
        INT64_MIN,
        -100,
        -1,
        0,
        1,
    };
    for (size_t i = 0; i < sizeof(invalid_pids) / sizeof(invalid_pids[0]); ++i) {
        int64_t bad = invalid_pids[i];
        kd_kill_pgroup(bad, SIGKILL);
        assert(kill_calls == 0);
        assert(waitpid_calls == 0);

        errno = 0;
        assert(kova_pal_child_signal(bad, 0) == -1);
        assert(errno == EINVAL);
        assert(kill_calls == 0);

        errno = 0;
        assert(kova_pal_child_signal(bad, 1) == -1);
        assert(errno == EINVAL);
        assert(kill_calls == 0);

        errno = 0;
        assert(kova_pal_child_status(bad, 0) == -1);
        assert(errno == EINVAL);
        assert(waitpid_calls == 0);
    }

    if (sizeof(pid_t) < sizeof(int64_t)) {
        uint64_t max_pid = ((uint64_t)1 << (sizeof(pid_t) * CHAR_BIT - 1)) - 1;
        uint64_t wrap_base = (uint64_t)1 << (sizeof(pid_t) * CHAR_BIT);
        int64_t overflowing_pids[] = {
            (int64_t)(max_pid + 1),       /* narrows to PID_MIN (negation UB) */
            (int64_t)(wrap_base - 1),     /* narrows to -1 (kill all!) */
            (int64_t)wrap_base,           /* narrows to 0 (kill own pgroup!) */
            (int64_t)(wrap_base + 1),     /* narrows to 1 (kill -1!) */
            (int64_t)(wrap_base + 42),    /* narrows to arbitrary pid 42 */
            INT64_MAX,
        };
        for (size_t i = 0; i < sizeof(overflowing_pids) / sizeof(overflowing_pids[0]); ++i) {
            int64_t bad = overflowing_pids[i];
            kd_kill_pgroup(bad, SIGKILL);
            assert(kill_calls == 0);
            assert(waitpid_calls == 0);

            errno = 0;
            assert(kova_pal_child_signal(bad, 0) == -1);
            assert(errno == EINVAL);
            assert(kill_calls == 0);

            errno = 0;
            assert(kova_pal_child_signal(bad, 1) == -1);
            assert(errno == EINVAL);
            assert(kill_calls == 0);

            errno = 0;
            assert(kova_pal_child_status(bad, 1) == -1);
            assert(errno == EINVAL);
            assert(waitpid_calls == 0);
        }
    }

    /* Valid PIDs continue to invoke kill/waitpid with exact targets. */
    kd_kill_pgroup(1234, SIGTERM);
    assert(kill_calls == 1);
    assert(last_kill_pid == -1234);
    assert(last_kill_sig == SIGTERM);
    assert(waitpid_calls == 0);

    kd_kill_pgroup(1234, SIGKILL);
    assert(kill_calls == 2);
    assert(last_kill_pid == -1234);
    assert(last_kill_sig == SIGKILL);
    assert(waitpid_calls == 1);
    assert(last_waitpid_pid == 1234);

    assert(kova_pal_child_signal(2345, 0) == 0);
    assert(kill_calls == 3);
    assert(last_kill_pid == 2345);
    assert(last_kill_sig == SIGKILL);

    assert(kova_pal_child_signal(2345, 1) == 0);
    assert(kill_calls == 4);
    assert(last_kill_pid == -2345);
    assert(last_kill_sig == SIGKILL);

    assert(kova_pal_child_status(2345, 0) == 0);
    assert(waitpid_calls == 2);
    assert(last_waitpid_pid == 2345);
}

static void test_spawn_arg_validation(void) {
    int fds[3] = {-1, -1, -1};
    char valid_args[] = "/bin/true";
    char non_nul[] = {'/', 'b', 'i', 'n'};
    char empty_prog[] = {'\0'};
    char trailing_bytes[] = "/bin/true\0extra";
    char too_few[] = "/bin/true";

    /* NULL args pointer must not dereference args[size - 1]. */
    errno = 0;
    assert(kova_pal_child_spawn(NULL, 10, 1, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    /* NULL fds pointer must be rejected before spawning. */
    errno = 0;
    assert(kova_pal_child_spawn(valid_args, sizeof(valid_args), 1, NULL) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    /* Zero size or zero argc or argc > size. */
    errno = 0;
    assert(kova_pal_child_spawn(valid_args, 0, 1, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    errno = 0;
    assert(kova_pal_child_spawn(valid_args, 0, 0, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    errno = 0;
    assert(kova_pal_child_spawn(valid_args, sizeof(valid_args), 0, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    errno = 0;
    assert(kova_pal_child_spawn(valid_args, 4, 5, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    /* Missing trailing NUL. */
    errno = 0;
    assert(kova_pal_child_spawn(non_nul, sizeof(non_nul), 1, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    /* Empty program path. */
    errno = 0;
    assert(kova_pal_child_spawn(empty_prog, sizeof(empty_prog), 1, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    /* Trailing unconsumed bytes when argc < actual packed strings. */
    errno = 0;
    assert(kova_pal_child_spawn(trailing_bytes, sizeof(trailing_bytes), 1, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    /* Fewer packed strings than argc. */
    errno = 0;
    assert(kova_pal_child_spawn(too_few, sizeof(too_few), 2, fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    /* Overflowing argc * sizeof(char *). */
    errno = 0;
    assert(kova_pal_child_spawn(valid_args, SIZE_MAX, SIZE_MAX / sizeof(char *), fds) == -1);
    assert(errno == EINVAL);
    assert(spawn_calls == 0);

    short expected_flags = POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_SETSIGDEF;
#ifdef POSIX_SPAWN_CLOEXEC_DEFAULT
    expected_flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif

    /* Valid packed arguments invoke posix_spawn with expected flags and populate fds. */
    assert(kova_pal_child_spawn(valid_args, sizeof(valid_args), 1, fds) == 4242);
    assert(spawn_calls == 1);
    assert(spawn_setflags_calls == 1);
    assert(last_spawn_flags == expected_flags);
    for (int i = 0; i < 3; ++i) {
        assert(fds[i] >= 0);
        close(fds[i]);
        fds[i] = -1;
    }

    /* Daemon worker spawn also sets expected flags (including CLOEXEC_DEFAULT on Darwin). */
    char *worker_argv[] = {"/bin/true", NULL};
    char *worker_env[] = {NULL};
    int wfds[3] = {-1, -1, -1};
    last_spawn_flags = 0;
    assert(kd_spawn_worker("/bin/true", (uintptr_t)worker_argv, (uintptr_t)worker_env, wfds) == 4242);
    assert(spawn_calls == 2);
    assert(spawn_setflags_calls == 2);
    assert(last_spawn_flags == expected_flags);
    for (int i = 0; i < 3; ++i) {
        assert(wfds[i] >= 0);
        close(wfds[i]);
        wfds[i] = -1;
    }
}

static void test_lock_open_eintr_and_flags(const char *tmpdir) {
    char existing_path[512];
    char create_path[512];
    char excl_path[512];
    int n1 = snprintf(existing_path, sizeof(existing_path), "%s/eintr_existing.lock", tmpdir);
    int n2 = snprintf(create_path, sizeof(create_path), "%s/eintr_create.lock", tmpdir);
    int n3 = snprintf(excl_path, sizeof(excl_path), "%s/eintr_excl.lock", tmpdir);
    assert(n1 > 0 && (size_t)n1 < sizeof(existing_path));
    assert(n2 > 0 && (size_t)n2 < sizeof(create_path));
    assert(n3 > 0 && (size_t)n3 < sizeof(excl_path));

    int seed = open(existing_path, O_RDWR | O_CREAT | O_TRUNC, 0600);
    assert(seed >= 0);
    close(seed);

    /* 1. Shared lock on existing file retries EINTR and stays read-only without O_CREAT. */
    reset_open_spy(1 << 0);
    int fd = kova_pal_flock(existing_path, 1);
    assert(fd >= 0);
    assert(open_log_count == 2);
    for (int i = 0; i < 2; ++i) {
        assert((open_flags_log[i] & O_ACCMODE) == O_RDONLY);
        assert((open_flags_log[i] & O_CREAT) == 0);
        assert((open_flags_log[i] & O_CLOEXEC) != 0);
        assert((open_flags_log[i] & O_NOFOLLOW) != 0);
    }
    kova_pal_unlock(fd);
    unlink(existing_path);

    /* 2. Shared lock on missing file retries EINTR on both probe and O_CREAT fallback. */
    unlink(create_path);
    reset_open_spy((1 << 0) | (1 << 2));
    fd = kova_pal_flock(create_path, 1);
    assert(fd >= 0);
    assert(open_log_count == 4);
    assert((open_flags_log[0] & O_ACCMODE) == O_RDONLY && (open_flags_log[0] & O_CREAT) == 0);
    assert((open_flags_log[1] & O_ACCMODE) == O_RDONLY && (open_flags_log[1] & O_CREAT) == 0);
    assert((open_flags_log[2] & O_ACCMODE) == O_RDONLY && (open_flags_log[2] & O_CREAT) != 0);
    assert((open_flags_log[3] & O_ACCMODE) == O_RDONLY && (open_flags_log[3] & O_CREAT) != 0);
    assert((open_flags_log[3] & O_CLOEXEC) != 0 && (open_flags_log[3] & O_NOFOLLOW) != 0);
    assert(open_mode_log[3] == 0600);
    kova_pal_unlock(fd);
    unlink(create_path);

    /* 3. Exclusive lock retries EINTR and keeps O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW (0600). */
    unlink(excl_path);
    reset_open_spy(1 << 0);
    fd = kova_pal_flock(excl_path, 0);
    assert(fd >= 0);
    assert(open_log_count == 2);
    for (int i = 0; i < 2; ++i) {
        assert((open_flags_log[i] & O_ACCMODE) == O_RDWR);
        assert((open_flags_log[i] & O_CREAT) != 0);
        assert((open_flags_log[i] & O_CLOEXEC) != 0);
        assert((open_flags_log[i] & O_NOFOLLOW) != 0);
        assert(open_mode_log[i] == 0600);
    }
    kova_pal_unlock(fd);

    /* 4. kd_lock retries EINTR and keeps O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW (0600). */
    reset_open_spy(1 << 0);
    fd = kd_lock(excl_path, 0);
    assert(fd >= 0);
    assert(open_log_count == 2);
    assert((open_flags_log[1] & O_ACCMODE) == O_RDWR);
    assert((open_flags_log[1] & O_CREAT) != 0);
    assert((open_flags_log[1] & O_CLOEXEC) != 0);
    assert((open_flags_log[1] & O_NOFOLLOW) != 0);
    assert(open_mode_log[1] == 0600);
    kova_pal_unlock(fd);
    unlink(excl_path);
}

int main(int argc, char **argv) {
    assert(argc == 2);
    test_io_sizes();
    test_pid_validation();
    test_spawn_arg_validation();
    test_lock_open_eintr_and_flags(argv[1]);
    return 0;
}
"""


INTEGRATION_HARNESS = r"""
#define _GNU_SOURCE
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
extern int64_t kd_chunk(int fd, void *buf, int64_t size);
extern int kd_output(int fd, const char *buf, int64_t size);
extern int kd_lock(const char *path, int blocking);
extern int kova_pal_flock(const char *path, int shared);
extern void kova_pal_unlock(int fd);
extern int kova_pal_symlink(const char *target, const char *path);
extern int64_t kova_pal_readlink(const char *path, void *buf, int64_t size);
extern void kd_kill_pgroup(int64_t pid, int sig);
extern int64_t kd_spawn_worker(const char *path, uintptr_t argv, uintptr_t env, int *fds);
extern int64_t kova_pal_child_spawn(char *args, size_t size, size_t argc, int *fds);
extern int kova_pal_child_signal(int64_t pid, int group);
extern int kova_pal_child_status(int64_t pid, int block);

static size_t drain_nonblocking(int fd, char *buf, size_t cap, int *saw_eof) {
    size_t got = 0;
    *saw_eof = 0;
    while (got < cap) {
        struct pollfd p = {fd, POLLIN, 0};
        int prc = poll(&p, 1, 5000);
        assert(prc >= 0);
        if (prc == 0) break;
        int64_t r = kd_chunk(fd, buf + got, (int64_t)(cap - got));
        if (r > 0) {
            got += (size_t)r;
        } else if (r == 0) {
            *saw_eof = 1;
            break;
        } else if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
            break;
        }
    }
    if (!*saw_eof && got == cap) {
        char extra = 0;
        struct pollfd p = {fd, POLLIN, 0};
        if (poll(&p, 1, 5000) > 0 && kd_chunk(fd, &extra, 1) == 0) {
            *saw_eof = 1;
        }
    }
    return got;
}

static void test_real_chunk_and_readlink(const char *tmpdir) {
    int sv[2] = {-1, -1};
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);
    assert(write(sv[1], "hello", 5) == 5);

    char buf[16] = {0};
    errno = 0;
    assert(kd_chunk(sv[0], buf, -5) == -1);
    assert(errno == EINVAL);

    /* Zero-length recv does not consume queued bytes. */
    assert(kd_chunk(sv[0], buf, 0) == 0);
    assert(kd_chunk(sv[0], buf, 5) == 5);
    assert(memcmp(buf, "hello", 5) == 0);
    close(sv[0]);
    close(sv[1]);

    char link_path[512];
    int n = snprintf(link_path, sizeof(link_path), "%s/pal_symlink", tmpdir);
    assert(n > 0 && (size_t)n < sizeof(link_path));
    assert(kova_pal_symlink("target_value", link_path) == 0);

    errno = 0;
    assert(kova_pal_readlink(link_path, buf, -1) == -1);
    assert(errno == EINVAL);

    /* Zero-length readlink preserves host readlink(2) semantics. */
    errno = 0;
    ssize_t expected_zero = readlink(link_path, buf, 0);
    int expected_errno = errno;
    errno = 0;
    int64_t actual_zero = kova_pal_readlink(link_path, buf, 0);
    assert(actual_zero == (int64_t)expected_zero);
    assert(errno == expected_errno);

    memset(buf, 0, sizeof(buf));
    int64_t rl = kova_pal_readlink(link_path, buf, (int64_t)sizeof(buf));
    assert(rl == 12);
    assert(memcmp(buf, "target_value", 12) == 0);
    unlink(link_path);
}

static void test_real_file_locks(const char *tmpdir) {
    char ro_path[512];
    char rw_path[512];
    char sym_target[512];
    char sym_path[512];
    char dangling_target[512];
    char dangling_path[512];
    assert(snprintf(ro_path, sizeof(ro_path), "%s/readonly.lock", tmpdir) < (int)sizeof(ro_path));
    assert(snprintf(rw_path, sizeof(rw_path), "%s/created.lock", tmpdir) < (int)sizeof(rw_path));
    assert(snprintf(sym_target, sizeof(sym_target), "%s/sym_target.lock", tmpdir) < (int)sizeof(sym_target));
    assert(snprintf(sym_path, sizeof(sym_path), "%s/sym.lock", tmpdir) < (int)sizeof(sym_path));
    assert(snprintf(dangling_target, sizeof(dangling_target), "%s/dangling_missing.lock", tmpdir) < (int)sizeof(dangling_target));
    assert(snprintf(dangling_path, sizeof(dangling_path), "%s/dangling.lock", tmpdir) < (int)sizeof(dangling_path));

    /* 1. Unprivileged shared lock succeeds on an existing 0444 regular file. */
    int seed = open(ro_path, O_RDWR | O_CREAT | O_TRUNC, 0600);
    assert(seed >= 0);
    assert(write(seed, "ro", 2) == 2);
    close(seed);
    assert(chmod(ro_path, 0444) == 0);
    if (geteuid() != 0) {
        errno = 0;
        assert(open(ro_path, O_RDWR) == -1);
        assert(errno == EACCES);
    }
    int ro1 = kova_pal_flock(ro_path, 1);
    assert(ro1 >= 0);
    assert((fcntl(ro1, F_GETFD) & FD_CLOEXEC) != 0);
    int ro2 = kova_pal_flock(ro_path, 1);
    assert(ro2 >= 0);
    assert((fcntl(ro2, F_GETFD) & FD_CLOEXEC) != 0);
    if (geteuid() != 0) {
        assert(kova_pal_flock(ro_path, 0) == -1);
    }
    kova_pal_unlock(ro1);
    kova_pal_unlock(ro2);
    assert(chmod(ro_path, 0600) == 0);
    unlink(ro_path);

    /* 2. Non-existent lock file is created with 0600; shared locks coexist and exclude exclusive. */
    unlink(rw_path);
    int s1 = kova_pal_flock(rw_path, 1);
    assert(s1 >= 0);
    assert((fcntl(s1, F_GETFD) & FD_CLOEXEC) != 0);
    struct stat st;
    assert(stat(rw_path, &st) == 0);
    assert(S_ISREG(st.st_mode));
    assert((st.st_mode & 0177) == 0);

    int s2 = kova_pal_flock(rw_path, 1);
    assert(s2 >= 0);
    assert(kova_pal_flock(rw_path, 0) == -2);
    assert(kd_lock(rw_path, 0) == -1);

    kova_pal_unlock(s1);
    assert(kova_pal_flock(rw_path, 0) == -2);
    kova_pal_unlock(s2);

    int ex = kova_pal_flock(rw_path, 0);
    assert(ex >= 0);
    assert((fcntl(ex, F_GETFD) & FD_CLOEXEC) != 0);
    assert(kova_pal_flock(rw_path, 1) == -2);
    assert(kova_pal_flock(rw_path, 0) == -2);
    kova_pal_unlock(ex);

    int kd = kd_lock(rw_path, 0);
    assert(kd >= 0);
    assert((fcntl(kd, F_GETFD) & FD_CLOEXEC) != 0);
    assert(kova_pal_flock(rw_path, 1) == -2);
    kova_pal_unlock(kd);
    unlink(rw_path);

    /* 3. Symlinks (existing target and dangling) are never followed. */
    int tf = open(sym_target, O_RDWR | O_CREAT | O_TRUNC, 0600);
    assert(tf >= 0);
    close(tf);
    assert(kova_pal_symlink(sym_target, sym_path) == 0);
    errno = 0;
    assert(kova_pal_flock(sym_path, 1) == -1);
    assert(errno == ELOOP);
    errno = 0;
    assert(kova_pal_flock(sym_path, 0) == -1);
    assert(errno == ELOOP);
    errno = 0;
    assert(kd_lock(sym_path, 0) == -1);
    assert(errno == ELOOP);

    unlink(dangling_target);
    assert(kova_pal_symlink(dangling_target, dangling_path) == 0);
    errno = 0;
    assert(kova_pal_flock(dangling_path, 1) == -1);
    assert(errno == ELOOP);
    assert(access(dangling_target, F_OK) == -1 && errno == ENOENT);

    unlink(sym_path);
    unlink(sym_target);
    unlink(dangling_path);
}

static void test_real_spawn_signal_and_reap(void) {
    /* 1. Streaming child stdin/stdout/stderr round-trip and timely EOF on half-close. */
    char io_args[] = "/bin/sh\0-c\0cat; printf 'err-eof' >&2\0";
    int fds[3] = {-1, -1, -1};
    int64_t pid = kova_pal_child_spawn(io_args, sizeof(io_args) - 1, 3, fds);
    assert(pid > 1);
    assert(kd_output(fds[0], "stdin-payload", 13) == 1);
    close(fds[0]);

    char out[64] = {0};
    char err[64] = {0};
    int out_eof = 0;
    int err_eof = 0;
    size_t got_out = drain_nonblocking(fds[1], out, sizeof(out) - 1, &out_eof);
    size_t got_err = drain_nonblocking(fds[2], err, sizeof(err) - 1, &err_eof);
    close(fds[1]);
    close(fds[2]);
    assert(kova_pal_child_status(pid, 1) == 0);
    assert(out_eof == 1 && got_out == 13 && memcmp(out, "stdin-payload", 13) == 0);
    assert(err_eof == 1 && got_err == 7 && memcmp(err, "err-eof", 7) == 0);

    /* 2. Daemon worker fd 3 duplex channel and stdout/stderr remain usable. */
    char *worker_argv[] = {"/bin/sh", "-c", "printf 'w-out'; printf 'w-err' >&2; printf 'w-fd3' >&3", NULL};
    int wfds[3] = {-1, -1, -1};
    int64_t wpid = kd_spawn_worker("/bin/sh", (uintptr_t)worker_argv, (uintptr_t)environ, wfds);
    assert(wpid > 1);
    char wfd3[32] = {0}, wout[32] = {0}, werr[32] = {0};
    int wfd3_eof = 0, wout_eof = 0, werr_eof = 0;
    size_t got_fd3 = drain_nonblocking(wfds[0], wfd3, sizeof(wfd3) - 1, &wfd3_eof);
    size_t got_wout = drain_nonblocking(wfds[1], wout, sizeof(wout) - 1, &wout_eof);
    size_t got_werr = drain_nonblocking(wfds[2], werr, sizeof(werr) - 1, &werr_eof);
    for (int i = 0; i < 3; ++i) close(wfds[i]);
    assert(kova_pal_child_status(wpid, 1) == 0);
    assert(wfd3_eof == 1 && got_fd3 == 5 && memcmp(wfd3, "w-fd3", 5) == 0);
    assert(wout_eof == 1 && got_wout == 5 && memcmp(wout, "w-out", 5) == 0);
    assert(werr_eof == 1 && got_werr == 5 && memcmp(werr, "w-err", 5) == 0);

    /* 3. Daemon serve readiness mode (fds == NULL) still receives byte over fd 3. */
    char *ready_argv[] = {"/bin/sh", "-c", "printf 'R' >&3", NULL};
    int64_t rpid = kd_spawn_worker("/bin/sh", (uintptr_t)ready_argv, (uintptr_t)environ, NULL);
    assert(rpid > 1);
    assert(kova_pal_child_status(rpid, 1) == 0);

    /* 4. Normal child_signal + child_status reaping. */
    char sleep_args[] = "/bin/sh\0-c\0sleep 30\0";
    int sfds[3] = {-1, -1, -1};
    int64_t spid = kova_pal_child_spawn(sleep_args, sizeof(sleep_args) - 1, 3, sfds);
    assert(spid > 1);
    assert(kova_pal_child_signal(spid, 1) == 0);
    int st = kova_pal_child_status(spid, 1);
    assert(st == 128 + SIGKILL);
    for (int i = 0; i < 3; ++i) close(sfds[i]);

    /* 5. Normal kd_kill_pgroup SIGKILL kills and reaps child. */
    int kfds[3] = {-1, -1, -1};
    int64_t kpid = kova_pal_child_spawn(sleep_args, sizeof(sleep_args) - 1, 3, kfds);
    assert(kpid > 1);
    kd_kill_pgroup(kpid, SIGKILL);
    assert(waitpid((pid_t)kpid, NULL, WNOHANG) == -1);
    assert(errno == ECHILD);
    for (int i = 0; i < 3; ++i) close(kfds[i]);
}

static int write_all_fd(int fd, const char *buf, size_t len) {
    while (len > 0) {
        ssize_t n = write(fd, buf, len);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        buf += (size_t)n;
        len -= (size_t)n;
    }
    return 0;
}

static int parse_nonneg_fd(const char *s, int *out) {
    if (!s || !*s) return -1;
    char *end = NULL;
    errno = 0;
    long v = strtol(s, &end, 10);
    if (errno != 0 || !end || *end != '\0' || v < 0 || v > INT_MAX) return -1;
    *out = (int)v;
    return 0;
}

static size_t probe_fd_with_bare_posix_spawn(const char *self_exe, int target_fd, char *out, size_t out_cap) {
    int pfd[2] = {-1, -1};
    assert(pipe(pfd) == 0);
    assert(fcntl(pfd[0], F_SETFD, FD_CLOEXEC) == 0);
    assert(fcntl(pfd[1], F_SETFD, FD_CLOEXEC) == 0);

    posix_spawn_file_actions_t actions;
    assert(posix_spawn_file_actions_init(&actions) == 0);
    assert(posix_spawn_file_actions_adddup2(&actions, pfd[1], 1) == 0);

    char fd_str[32];
    int n = snprintf(fd_str, sizeof(fd_str), "%d", target_fd);
    assert(n > 0 && (size_t)n < sizeof(fd_str));
    char *argv[] = {(char *)self_exe, "--probe-fd", fd_str, "1", NULL};

    pid_t pid = -1;
    assert(posix_spawn(&pid, self_exe, &actions, NULL, argv, environ) == 0);
    posix_spawn_file_actions_destroy(&actions);
    close(pfd[1]);

    size_t got = 0;
    while (got + 1 < out_cap) {
        ssize_t r = read(pfd[0], out + got, out_cap - 1 - got);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) break;
        got += (size_t)r;
    }
    out[got] = '\0';
    close(pfd[0]);

    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    assert(WIFEXITED(status) && WEXITSTATUS(status) == 0);
    return got;
}

static void test_fd_probe_self_check(const char *self_exe, const char *tmpdir) {
    char sentinel[512];
    assert(snprintf(sentinel, sizeof(sentinel), "%s/probe_self_check.tmp", tmpdir) < (int)sizeof(sentinel));
    int raw = open(sentinel, O_RDWR | O_CREAT | O_TRUNC, 0600);
    assert(raw >= 0);
    int probe_fd = fcntl(raw, F_DUPFD, 10);
    close(raw);
    assert(probe_fd >= 10);

    /* Without FD_CLOEXEC and without POSIX_SPAWN_CLOEXEC_DEFAULT, probe must report LEAKED. */
    assert(fcntl(probe_fd, F_SETFD, 0) == 0);
    char out[32] = {0};
    size_t got = probe_fd_with_bare_posix_spawn(self_exe, probe_fd, out, sizeof(out));
    assert(got == 6 && memcmp(out, "LEAKED", 6) == 0);

    /* With FD_CLOEXEC set, probe must report ISOLATED and --probe-fd-ready must succeed. */
    assert(fcntl(probe_fd, F_SETFD, FD_CLOEXEC) == 0);
    memset(out, 0, sizeof(out));
    got = probe_fd_with_bare_posix_spawn(self_exe, probe_fd, out, sizeof(out));
    assert(got == 8 && memcmp(out, "ISOLATED", 8) == 0);

    char fd_str[32];
    int n = snprintf(fd_str, sizeof(fd_str), "%d", probe_fd);
    assert(n > 0 && (size_t)n < sizeof(fd_str));
    char *rargv[] = {(char *)self_exe, "--probe-fd-ready", fd_str, NULL};
    int64_t rpid = kd_spawn_worker(self_exe, (uintptr_t)rargv, (uintptr_t)environ, NULL);
    assert(rpid > 1);
    assert(kova_pal_child_status(rpid, 1) == 0);

    close(probe_fd);
    unlink(sentinel);
}

#ifdef __APPLE__
static void test_darwin_spawn_fd_isolation(const char *self_exe, const char *tmpdir) {
    char sentinel[512];
    assert(snprintf(sentinel, sizeof(sentinel), "%s/non_cloexec.tmp", tmpdir) < (int)sizeof(sentinel));
    int raw = open(sentinel, O_RDWR | O_CREAT | O_TRUNC, 0600);
    assert(raw >= 0);
    int leaked_fd = fcntl(raw, F_DUPFD, 10);
    close(raw);
    assert(leaked_fd >= 10);
    /* Explicitly clear FD_CLOEXEC so the fd leaks without POSIX_SPAWN_CLOEXEC_DEFAULT. */
    assert(fcntl(leaked_fd, F_SETFD, 0) == 0);

    char fd_str[32];
    int fd_len = snprintf(fd_str, sizeof(fd_str), "%d", leaked_fd);
    assert(fd_len > 0 && (size_t)fd_len < sizeof(fd_str));

    /* 0. Positive control: bare posix_spawn without POSIX_SPAWN_CLOEXEC_DEFAULT leaks leaked_fd. */
    char base_out[32] = {0};
    size_t base_got = probe_fd_with_bare_posix_spawn(self_exe, leaked_fd, base_out, sizeof(base_out));
    assert(base_got == 6 && memcmp(base_out, "LEAKED", 6) == 0);

    /* 1. Streaming child must not inherit leaked_fd. */
    char packed[PATH_MAX + 128];
    size_t exe_len = strlen(self_exe) + 1;
    size_t pos = 0;
    assert(exe_len + 11 + (size_t)fd_len + 1 + 2 <= sizeof(packed));
    memcpy(packed + pos, self_exe, exe_len); pos += exe_len;
    memcpy(packed + pos, "--probe-fd", 11); pos += 11;
    memcpy(packed + pos, fd_str, (size_t)fd_len + 1); pos += (size_t)fd_len + 1;
    memcpy(packed + pos, "1", 2); pos += 2;

    int sfds[3] = {-1, -1, -1};
    int64_t spid = kova_pal_child_spawn(packed, pos, 4, sfds);
    assert(spid > 1);
    close(sfds[0]);
    char sout[32] = {0};
    int seof = 0;
    size_t sgot = drain_nonblocking(sfds[1], sout, sizeof(sout) - 1, &seof);
    close(sfds[1]);
    close(sfds[2]);
    assert(kova_pal_child_status(spid, 1) == 0);
    assert(seof == 1 && sgot == 8 && memcmp(sout, "ISOLATED", 8) == 0);

    /* 2. Daemon worker (wfds != NULL) must not inherit leaked_fd, while fd 3 remains open. */
    char *wargv[] = {(char *)self_exe, "--probe-fd", fd_str, "3", NULL};
    int wfds[3] = {-1, -1, -1};
    int64_t wpid = kd_spawn_worker(self_exe, (uintptr_t)wargv, (uintptr_t)environ, wfds);
    assert(wpid > 1);
    char wout[32] = {0};
    int weof = 0;
    size_t wgot = drain_nonblocking(wfds[0], wout, sizeof(wout) - 1, &weof);
    for (int i = 0; i < 3; ++i) close(wfds[i]);
    assert(kova_pal_child_status(wpid, 1) == 0);
    assert(weof == 1 && wgot == 8 && memcmp(wout, "ISOLATED", 8) == 0);

    /* 3. Daemon serve readiness (fds == NULL) must not inherit leaked_fd, while fd 3 readiness works. */
    char *rargv[] = {(char *)self_exe, "--probe-fd-ready", fd_str, NULL};
    int64_t rpid = kd_spawn_worker(self_exe, (uintptr_t)rargv, (uintptr_t)environ, NULL);
    assert(rpid > 1);
    assert(kova_pal_child_status(rpid, 1) == 0);

    close(leaked_fd);
    unlink(sentinel);
}
#endif

int main(int argc, char **argv) {
    if (argc == 4 && strcmp(argv[1], "--probe-fd") == 0) {
        int target_fd = -1;
        int report_fd = -1;
        if (parse_nonneg_fd(argv[2], &target_fd) != 0 || parse_nonneg_fd(argv[3], &report_fd) != 0) {
            return 2;
        }
        errno = 0;
        int fl = fcntl(target_fd, F_GETFD);
        if (fl >= 0) {
            return write_all_fd(report_fd, "LEAKED", 6) == 0 ? 0 : 3;
        }
        if (errno == EBADF) {
            return write_all_fd(report_fd, "ISOLATED", 8) == 0 ? 0 : 3;
        }
        return 2;
    }
    if (argc == 3 && strcmp(argv[1], "--probe-fd-ready") == 0) {
        int target_fd = -1;
        if (parse_nonneg_fd(argv[2], &target_fd) != 0) {
            return 2;
        }
        errno = 0;
        int fl = fcntl(target_fd, F_GETFD);
        if (fl == -1 && errno == EBADF) {
            return write_all_fd(3, "R", 1) == 0 ? 0 : 3;
        }
        return 1;
    }

    assert(argc == 2);
    test_real_chunk_and_readlink(argv[1]);
    test_real_file_locks(argv[1]);
    test_real_spawn_signal_and_reap();
    test_fd_probe_self_check(argv[0], argv[1]);
#ifdef __APPLE__
    test_darwin_spawn_fd_isolation(argv[0], argv[1]);
#endif
    return 0;
}
"""


class DaemonPalValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if sys.platform == "win32":
            raise unittest.SkipTest("POSIX daemon PAL tests require a POSIX host")
        cls.cc = find_c_compiler()
        if not cls.cc:
            raise unittest.SkipTest("C compiler is required for daemon PAL tests")

    def run_cmd(self, args, cwd=ROOT):
        res = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            res.returncode,
            0,
            f"command failed: {args}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )
        return res

    def test_syscall_doubles_default_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "spy_default.c"
            exe = Path(tmp) / "spy_default"
            src.write_text(SPY_HARNESS, encoding="utf-8")
            self.run_cmd(
                [self.cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT), str(src), "-o", str(exe)]
            )
            self.run_cmd([str(exe), tmp])

    def test_syscall_doubles_narrow_io_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "spy_narrow.c"
            exe = Path(tmp) / "spy_narrow"
            src.write_text(SPY_HARNESS, encoding="utf-8")
            self.run_cmd(
                [
                    self.cc,
                    "-std=c11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-DTEST_NARROW_IO_LIMITS",
                    "-I",
                    str(ROOT),
                    str(src),
                    "-o",
                    str(exe),
                ]
            )
            self.run_cmd([str(exe), tmp])

    def test_syscall_doubles_darwin_cloexec_default_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "spy_cloexec.c"
            exe = Path(tmp) / "spy_cloexec"
            src.write_text(SPY_HARNESS, encoding="utf-8")
            extra_flags = [] if sys.platform == "darwin" else ["-DPOSIX_SPAWN_CLOEXEC_DEFAULT=0x4000"]
            self.run_cmd(
                [
                    self.cc,
                    "-std=c11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    *extra_flags,
                    "-I",
                    str(ROOT),
                    str(src),
                    "-o",
                    str(exe),
                ]
            )
            self.run_cmd([str(exe), tmp])

    def test_real_posix_pal_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "integration.c"
            exe = Path(tmp) / "integration"
            src.write_text(INTEGRATION_HARNESS, encoding="utf-8")
            self.run_cmd(
                [
                    self.cc,
                    "-std=c11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    str(PAL_SOURCE),
                    str(src),
                    "-o",
                    str(exe),
                ]
            )
            self.run_cmd([str(exe), tmp])

    def test_windows_and_bridge_loader_branches_syntax(self):
        self.run_cmd(
            [
                self.cc,
                "-std=c11",
                "-fsyntax-only",
                "-Wall",
                "-Wextra",
                "-Wno-unused-parameter",
                "-Werror",
                "-D_WIN32",
                str(PAL_SOURCE),
            ]
        )
        self.run_cmd(
            [
                self.cc,
                "-std=c11",
                "-fsyntax-only",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-DKD_BRIDGE_LOADER",
                '-DKD_BRIDGE_NAME="libkova_llvm_bridge.so"',
                str(PAL_SOURCE),
            ]
        )
        self.run_cmd(
            [
                self.cc,
                "-std=c11",
                "-fsyntax-only",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-D_POSIX_C_SOURCE=200809L",
                str(PAL_SOURCE),
            ]
        )


if __name__ == "__main__":
    unittest.main()
