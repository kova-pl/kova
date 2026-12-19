"""R22-01 POSIX daemon PAL length, PID, and packed-argument validation tests."""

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
#include <sys/file.h>
#include <sys/socket.h>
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

#define recv spy_recv
#define readlink spy_readlink
#define kill spy_kill
#define waitpid spy_waitpid
#define posix_spawn spy_posix_spawn

#include "runtime/native/rt_host_daemon_pal.c"

#undef recv
#undef readlink
#undef kill
#undef waitpid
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

    /* Valid packed arguments invoke posix_spawn and populate fds. */
    assert(kova_pal_child_spawn(valid_args, sizeof(valid_args), 1, fds) == 4242);
    assert(spawn_calls == 1);
    for (int i = 0; i < 3; ++i) {
        assert(fds[i] >= 0);
        close(fds[i]);
        fds[i] = -1;
    }
}

int main(void) {
    test_io_sizes();
    test_pid_validation();
    test_spawn_arg_validation();
    return 0;
}
"""


INTEGRATION_HARNESS = r"""
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

extern int64_t kd_chunk(int fd, void *buf, int64_t size);
extern int kova_pal_symlink(const char *target, const char *path);
extern int64_t kova_pal_readlink(const char *path, void *buf, int64_t size);
extern void kd_kill_pgroup(int64_t pid, int sig);
extern int64_t kova_pal_child_spawn(char *args, size_t size, size_t argc, int *fds);
extern int kova_pal_child_signal(int64_t pid, int group);
extern int kova_pal_child_status(int64_t pid, int block);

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

static void test_real_spawn_signal_and_reap(void) {
    /* 1. Normal spawn, pipe I/O, and clean exit status reaping. */
    char echo_args[] = "/bin/sh\0-c\0printf 'ok:%s' \"$1\"\0sh\0\0";
    int fds[3] = {-1, -1, -1};
    int64_t pid = kova_pal_child_spawn(echo_args, sizeof(echo_args) - 1, 5, fds);
    assert(pid > 1);
    close(fds[0]);

    char out[32] = {0};
    size_t got = 0;
    while (got < sizeof(out) - 1) {
        struct pollfd p = {fds[1], POLLIN, 0};
        int prc = poll(&p, 1, 5000);
        assert(prc >= 0);
        if (prc == 0) break;
        int64_t r = kd_chunk(fds[1], out + got, (int64_t)(sizeof(out) - 1 - got));
        if (r > 0) {
            got += (size_t)r;
        } else if (r == 0) {
            break;
        } else if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
            break;
        }
    }
    close(fds[1]);
    close(fds[2]);
    assert(kova_pal_child_status(pid, 1) == 0);
    assert(got == 3 && memcmp(out, "ok:", 3) == 0);

    /* 2. Normal child_signal + child_status reaping. */
    char sleep_args[] = "/bin/sh\0-c\0sleep 30\0";
    int sfds[3] = {-1, -1, -1};
    int64_t spid = kova_pal_child_spawn(sleep_args, sizeof(sleep_args) - 1, 3, sfds);
    assert(spid > 1);
    assert(kova_pal_child_signal(spid, 1) == 0);
    int st = kova_pal_child_status(spid, 1);
    assert(st == 128 + SIGKILL);
    for (int i = 0; i < 3; ++i) close(sfds[i]);

    /* 3. Normal kd_kill_pgroup SIGKILL kills and reaps child. */
    int kfds[3] = {-1, -1, -1};
    int64_t kpid = kova_pal_child_spawn(sleep_args, sizeof(sleep_args) - 1, 3, kfds);
    assert(kpid > 1);
    kd_kill_pgroup(kpid, SIGKILL);
    assert(waitpid((pid_t)kpid, NULL, WNOHANG) == -1);
    assert(errno == ECHILD);
    for (int i = 0; i < 3; ++i) close(kfds[i]);
}

int main(int argc, char **argv) {
    assert(argc == 2);
    test_real_chunk_and_readlink(argv[1]);
    test_real_spawn_signal_and_reap();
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
            self.run_cmd([str(exe)])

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
            self.run_cmd([str(exe)])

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


if __name__ == "__main__":
    unittest.main()
