"""R39-F PR-01: Process-tree termination and handle-cleanup tests for kova_pal_debug_os.c and rt_host_os.c."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PAL_OS_C = ROOT / "runtime" / "native" / "kova_pal_debug_os.c"
HOST_OS_C = ROOT / "runtime" / "native" / "rt_host_os.c"
RUNTIME_ABI_INC = ROOT / "runtime" / "abi" / "include"
RUNTIME_NATIVE_INC = ROOT / "runtime" / "native"


def _load_standalone_stubs() -> tuple[str, str, str]:
    helper_path = Path(__file__).with_name("test_r36_process_ext.py")
    spec = importlib.util.spec_from_file_location("_r36_process_ext_stubs", helper_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load standalone stubs from {helper_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return (
        mod.HOST_OS_STANDALONE_STUBS_C,
        mod.PAL_OS_POSIX_STANDALONE_STUBS_C,
        mod.PAL_OS_WINDOWS_STANDALONE_STUBS_C,
    )


HOST_OS_STUBS_C, PAL_OS_POSIX_STUBS_C, PAL_OS_WINDOWS_STUBS_C = _load_standalone_stubs()


def _check_balanced_ifdefs(text: str, label: str) -> None:
    depth = 0
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        if not stripped.startswith("#"):
            continue
        directive = stripped[1:].lstrip().split(None, 1)[0] if stripped[1:].lstrip() else ""
        if directive in ("if", "ifdef", "ifndef"):
            depth += 1
        elif directive in ("elif", "else"):
            if depth <= 0:
                raise AssertionError(f"{label}:{lineno}: unmatched #{directive}")
        elif directive == "endif":
            depth -= 1
            if depth < 0:
                raise AssertionError(f"{label}:{lineno}: extra #endif")
    if depth != 0:
        raise AssertionError(f"{label}: unbalanced preprocessor conditionals (depth={depth})")


def _find_c_compiler() -> str | None:
    if os.environ.get("CC"):
        return os.environ["CC"]
    candidates = ("cc", "clang", "gcc") if os.name != "nt" else ("clang", "gcc", "cl", "clang-cl")
    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return found
    return None


def _build_compile_cmd(
    cc: str,
    src: Path,
    exe: Path,
    obj: Path,
) -> list[str]:
    win = os.name == "nt"
    stem = Path(cc.replace("\\", "/")).stem.lower()
    if win and stem in ("cl", "clang-cl"):
        c11_flags = ["/std:c11", "/experimental:c11atomics"] if stem == "cl" else ["/clang:-std=c11"]
        return [
            cc,
            "/nologo",
            *c11_flags,
            "/utf-8",
            "/O2",
            "/DWIN32_LEAN_AND_MEAN",
            "/DNOMINMAX",
            "/D_CRT_SECURE_NO_WARNINGS",
            f"/I{RUNTIME_ABI_INC}",
            f"/I{RUNTIME_NATIVE_INC}",
            str(src),
            f"/Fo:{obj}",
            f"/Fe:{exe}",
            "ws2_32.lib",
            "psapi.lib",
        ]
    cmd = [
        cc,
        "-std=c11",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        f"-I{RUNTIME_ABI_INC}",
        f"-I{RUNTIME_NATIVE_INC}",
        str(src),
        "-o",
        str(exe),
    ]
    if win:
        cmd.extend([
            "-DWIN32_LEAN_AND_MEAN",
            "-DNOMINMAX",
            "-D_CRT_SECURE_NO_WARNINGS",
            "-lws2_32",
            "-lpsapi",
        ])
    else:
        cmd.append("-lpthread")
        if sys.platform.startswith("linux"):
            cmd.append("-ldl")
    return cmd


POSIX_KILL_MOCK_HARNESS_C = r"""
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include <assert.h>
#include <errno.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

typedef struct {
    pid_t pids[8];
    int sigs[8];
    int count;
    int step;
} kill_mock_t;

static kill_mock_t g_km;

static int mock_kill(pid_t pid, int sig) {
    assert(g_km.count < 8);
    g_km.pids[g_km.count] = pid;
    g_km.sigs[g_km.count] = sig;
    g_km.count++;
    int s = g_km.step++;
    if (s == 0) {
        errno = EINTR;
        return -1;
    }
    if (s == 1) {
        errno = ESRCH;
        return -1;
    }
    if (s == 2) {
        errno = EINTR;
        return -1;
    }
    return 0;
}

#define kill mock_kill
#include "rt_host_os.c"
#undef kill

__HOST_OS_STUBS__

int main(void) {
    /* 1. pid <= 0 must never call kill (protects parent process group). */
    memset(&g_km, 0, sizeof(g_km));
    host_posix_kill_process_tree(0, SIGKILL);
    host_posix_kill_process_tree(-1, SIGKILL);
    host_posix_kill_process_tree(-42, SIGTERM);
    assert(g_km.count == 0);

    /* 2. EINTR on kill(-pid) retries, ESRCH falls back to kill(pid), EINTR on kill(pid) retries. */
    memset(&g_km, 0, sizeof(g_km));
    host_posix_kill_process_tree(12345, SIGKILL);
    assert(g_km.count == 4);
    assert(g_km.pids[0] == -12345 && g_km.sigs[0] == SIGKILL);
    assert(g_km.pids[1] == -12345 && g_km.sigs[1] == SIGKILL);
    assert(g_km.pids[2] == 12345 && g_km.sigs[2] == SIGKILL);
    assert(g_km.pids[3] == 12345 && g_km.sigs[3] == SIGKILL);

    printf("POSIX_KILL_MOCK_OK\n");
    return 0;
}
"""


POSIX_PROCESS_TREE_HARNESS_C = r"""
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#if defined(__linux__)
#include <sys/prctl.h>
#endif

#include "kova_pal_debug_os.c"
#include "rt_host_os.c"

__PAL_OS_POSIX_STUBS__

static void sleep_ms(int ms) {
    struct timespec ts;
    ts.tv_sec = ms / 1000;
    ts.tv_nsec = (long)(ms % 1000) * 1000000L;
    while (nanosleep(&ts, &ts) < 0 && errno == EINTR) {}
}

static bool pid_is_dead_or_zombie(pid_t pid) {
    if (kill(pid, 0) < 0 && errno == ESRCH) {
        return true;
    }
    int st = 0;
    pid_t rc = waitpid(pid, &st, WNOHANG);
    if (rc == pid) {
        return true;
    }
#if defined(__linux__)
    char stat_path[64];
    snprintf(stat_path, sizeof(stat_path), "/proc/%ld/stat", (long)pid);
    FILE* f = fopen(stat_path, "r");
    if (!f) {
        return errno == ENOENT;
    }
    char buf[512];
    size_t n = fread(buf, 1, sizeof(buf) - 1, f);
    fclose(f);
    buf[n] = '\0';
    char* rparen = strrchr(buf, ')');
    if (rparen && rparen[1] == ' ' && (rparen[2] == 'Z' || rparen[2] == 'X')) {
        return true;
    }
#endif
    return false;
}

static bool wait_pid_gone(pid_t pid, int max_ms) {
    int waited = 0;
    while (waited < max_ms) {
        if (pid_is_dead_or_zombie(pid)) {
            return true;
        }
        sleep_ms(10);
        waited += 10;
    }
    return pid_is_dead_or_zombie(pid);
}

static size_t pack_argv3(uint8_t* dst, const char* a0, const char* a1, const char* a2) {
    size_t off = 0;
    const char* items[3] = { a0, a1, a2 };
    for (int i = 0; i < 3; ++i) {
        size_t n = strlen(items[i]) + 1;
        memcpy(dst + off, items[i], n);
        off += n;
    }
    return off;
}

static void wait_file_line(const char* path, char* line, size_t cap, int max_ms) {
    int waited = 0;
    line[0] = '\0';
    while (waited < max_ms) {
        FILE* f = fopen(path, "r");
        if (f) {
            if (fgets(line, (int)cap, f) && strchr(line, '\n')) {
                fclose(f);
                return;
            }
            fclose(f);
        }
        sleep_ms(10);
        waited += 10;
    }
}

int main(int argc, char** argv) {
    assert(argc >= 3);
    const char* py = argv[1];
    const char* tmpdir = argv[2];
#if defined(__linux__) && defined(PR_SET_CHILD_SUBREAPER)
    (void)prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0);
#endif
    const pid_t parent_pgid = getpgrp();
#if defined(__APPLE__)
    char** host_env = *_NSGetEnviron();
#else
    char** host_env = environ;
#endif

    /* 1. kova_rt_process_run_ext: grandchild spawned in child pgroup is killed on timeout. */
    {
        uint8_t packed[4096];
        const char* script =
            "import os, subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "sys.stdout.write(f'{os.getpid()} {os.getpgrp()} {gc.pid}\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            0u, NULL, 0,
            65536, INT64_C(400000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_timed_out(handle) == 1);
        assert(kova_rt_process_result_signal(handle) == SIGKILL);
        int64_t out_len = kova_rt_process_result_len(handle, 0);
        assert(out_len > 0);
        char line[128];
        size_t copy_len = (size_t)out_len < sizeof(line) - 1 ? (size_t)out_len : sizeof(line) - 1;
        memcpy(line, ((const kova_rt_proc_result_t*)(intptr_t)handle)->streams[0], copy_len);
        line[copy_len] = '\0';
        kova_rt_process_result_destroy(handle);

        long cpid = 0, cpgid = 0, gcpid = 0;
        assert(sscanf(line, "%ld %ld %ld", &cpid, &cpgid, &gcpid) == 3);
        assert(cpid > 0 && gcpid > 0);
        assert(cpgid == cpid);
        assert(cpgid != (long)parent_pgid);
        assert(wait_pid_gone((pid_t)gcpid, 1500));
    }

    /* 1b. kova_rt_process_run_ext: leader exits immediately while grandchild holds stdout -> killed on timeout. */
    {
        uint8_t packed[4096];
        const char* script =
            "import os, subprocess, sys\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "sys.stdout.write(f'{os.getpid()} {os.getpgrp()} {gc.pid}\\n')\n"
            "sys.stdout.flush()\n";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            0u, NULL, 0,
            65536, INT64_C(300000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_timed_out(handle) == 1);
        int64_t out_len = kova_rt_process_result_len(handle, 0);
        assert(out_len > 0);
        char line[128];
        size_t copy_len = (size_t)out_len < sizeof(line) - 1 ? (size_t)out_len : sizeof(line) - 1;
        memcpy(line, ((const kova_rt_proc_result_t*)(intptr_t)handle)->streams[0], copy_len);
        line[copy_len] = '\0';
        kova_rt_process_result_destroy(handle);

        long cpid = 0, cpgid = 0, gcpid = 0;
        assert(sscanf(line, "%ld %ld %ld", &cpid, &cpgid, &gcpid) == 3);
        assert(cpid > 0 && gcpid > 0);
        assert(cpgid == cpid);
        assert(cpgid != (long)parent_pgid);
        assert(wait_pid_gone((pid_t)gcpid, 1500));
    }

    /* 2. kova_pal_process_start / kill / reap / release: kills grandchild in process group. */
    {
        const char* script =
            "import os, subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "sys.stdout.write(f'{os.getpid()} {os.getpgrp()} {gc.pid}\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n";
        const char* cargv[] = { py, "-c", script, NULL };
        process_t proc;
        memset(&proc, 0, sizeof(proc));
        assert(kova_pal_process_start(&proc, cargv, NULL, NULL));

        char line[128];
        size_t used = 0;
        int waited = 0;
        while (waited < 3000) {
            int32_t n = kova_pal_process_read(&proc, 0, (uint8_t*)line + used, sizeof(line) - 1 - used);
            if (n > 0) {
                used += (size_t)n;
                line[used] = '\0';
                if (strchr(line, '\n')) break;
            }
            sleep_ms(10);
            waited += 10;
        }
        assert(used > 0);
        long cpid = 0, cpgid = 0, gcpid = 0;
        assert(sscanf(line, "%ld %ld %ld", &cpid, &cpgid, &gcpid) == 3);
        assert(cpid > 0 && gcpid > 0);
        assert(cpgid == cpid);
        assert(cpgid != (long)parent_pgid);

        kova_pal_process_kill(&proc);
        kova_pal_process_reap(&proc);
        kova_pal_process_close_reader(&proc, 0, NULL);
        kova_pal_process_close_reader(&proc, 1, NULL);
        kova_pal_process_release(&proc);

        assert(wait_pid_gone((pid_t)gcpid, 1500));
    }

    /* 3. kova_pal_process_*: early-exiting child leaves grandchild holding stdout; forced close kills tree. */
    {
        const char* script =
            "import os, subprocess, sys\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "sys.stdout.write(f'{os.getpid()} {os.getpgrp()} {gc.pid}\\n')\n"
            "sys.stdout.flush()\n"
            "sys.exit(0)\n";
        const char* cargv[] = { py, "-c", script, NULL };
        process_t proc;
        memset(&proc, 0, sizeof(proc));
        assert(kova_pal_process_start(&proc, cargv, NULL, NULL));

        char line[128];
        size_t used = 0;
        int waited = 0;
        while (waited < 3000) {
            int32_t n = kova_pal_process_read(&proc, 0, (uint8_t*)line + used, sizeof(line) - 1 - used);
            if (n > 0) {
                used += (size_t)n;
                line[used] = '\0';
                if (strchr(line, '\n')) break;
            }
            sleep_ms(10);
            waited += 10;
        }
        assert(used > 0);
        long cpid = 0, cpgid = 0, gcpid = 0;
        assert(sscanf(line, "%ld %ld %ld", &cpid, &cpgid, &gcpid) == 3);
        assert(cpid > 0 && gcpid > 0);
        assert(cpgid == cpid);
        assert(cpgid != (long)parent_pgid);

        kova_pal_process_output_t out;
        memset(&out, 0, sizeof(out));
        waited = 0;
        while (waited < 3000 && kova_pal_process_alive(&proc)) {
            assert(kova_pal_process_status(&proc, &out));
            if (!kova_pal_process_alive(&proc)) break;
            sleep_ms(10);
            waited += 10;
        }
        assert(!kova_pal_process_alive(&proc));
        assert(out.exit_code == 0);
        assert(out.signal_num == 0);

        /* Grandchild still holds stdout open (EAGAIN -> -2) and is alive. */
        uint8_t scratch[32];
        int32_t probe = kova_pal_process_read(&proc, 0, scratch, sizeof(scratch));
        assert(probe == -2);
        assert(!pid_is_dead_or_zombie((pid_t)gcpid));

        /* Simulate timeout/cancel cleanup path where upper layer skips kova_pal_process_kill. */
        kova_pal_process_close_reader(&proc, 0, NULL);
        kova_pal_process_close_reader(&proc, 1, NULL);
        kova_pal_process_release(&proc);

        assert(wait_pid_gone((pid_t)gcpid, 1500));
        int st = 0;
        assert(waitpid((pid_t)cpid, &st, WNOHANG) < 0 && errno == ECHILD);
    }

    /* 4. kova_pal_host_spawn + kova_pal_host_wait: normal exit code preserved. */
    {
        char* cargv[] = { (char*)py, "-c", "import sys; sys.exit(42)", NULL };
        char* cenv[] = { NULL };
        intptr_t child = kova_pal_host_spawn(py, NULL, (uintptr_t)cargv, (uintptr_t)cenv, 1);
        assert(child > 0);
        assert(kova_pal_host_wait(child) == 42);
    }

    /* 5. kova_pal_host_spawn + kova_pal_host_stop: terminates child + grandchild, preserves parent. */
    {
        char pidfile[512];
        snprintf(pidfile, sizeof(pidfile), "%s/host_tree_pids.txt", tmpdir);
        const char* script =
            "import os, subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "with open(sys.argv[1], 'w') as f:\n"
            "    f.write(f'{os.getpid()} {os.getpgrp()} {gc.pid}\\n')\n"
            "time.sleep(60)\n";
        char* cargv[] = { (char*)py, "-c", (char*)script, pidfile, NULL };
        intptr_t child = kova_pal_host_spawn(py, NULL, (uintptr_t)cargv, (uintptr_t)host_env, 1);
        assert(child > 0);

        char line[128];
        wait_file_line(pidfile, line, sizeof(line), 3000);
        long cpid = 0, cpgid = 0, gcpid = 0;
        assert(sscanf(line, "%ld %ld %ld", &cpid, &cpgid, &gcpid) == 3);
        assert(cpid == (long)child);
        assert(cpgid == cpid);
        assert(cpgid != (long)parent_pgid);

        kova_pal_host_stop(child, true);
        assert(wait_pid_gone((pid_t)gcpid, 1500));

        /* Invalid handles must be no-ops and never signal parent. */
        kova_pal_host_stop(0, true);
        kova_pal_host_stop(-1, true);
    }

    /* 6. rt_host_os: leader exits on SIGTERM while grandchild ignores SIGTERM -> reaped stays false until SIGKILL. */
    {
        char pidfile[512];
        snprintf(pidfile, sizeof(pidfile), "%s/host_sigterm_escalate.txt", tmpdir);
        const char* script =
            "import os, subprocess, sys, time\n"
            "gc_code = (\n"
            "    'import os, signal, sys, time\\n'\n"
            "    'signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n'\n"
            "    'with open(sys.argv[1], \"w\") as f:\\n'\n"
            "    '    f.write(f\"{sys.argv[2]} {os.getpgrp()} {os.getpid()}\\\\n\")\\n'\n"
            "    'time.sleep(60)\\n'\n"
            ")\n"
            "subprocess.Popen([sys.executable, '-c', gc_code, sys.argv[1], str(os.getpid())])\n"
            "time.sleep(60)\n";
        char* cargv[] = { (char*)py, "-c", (char*)script, pidfile, NULL };
        intptr_t child = kova_pal_host_spawn(py, NULL, (uintptr_t)cargv, (uintptr_t)host_env, 1);
        assert(child > 0);

        char line[128];
        wait_file_line(pidfile, line, sizeof(line), 3000);
        long cpid = 0, cpgid = 0, gcpid = 0;
        assert(sscanf(line, "%ld %ld %ld", &cpid, &cpgid, &gcpid) == 3);
        assert(cpid == (long)child);
        assert(cpgid == cpid);
        assert(cpgid != (long)parent_pgid);

        /* Soft stop (SIGTERM): leader dies, grandchild ignores SIGTERM. */
        kova_pal_host_stop(child, false);
        for (int i = 0; i < 20; ++i) {
            assert(!kova_pal_host_reaped(child));
            sleep_ms(10);
        }
        assert(!pid_is_dead_or_zombie((pid_t)gcpid));

        /* Escalate to force stop (SIGKILL): consumes child handle, kills grandchild, reaps leader. */
        kova_pal_host_stop(child, true);
        assert(wait_pid_gone((pid_t)gcpid, 1500));
        assert(pid_is_dead_or_zombie((pid_t)cpid));
    }

    /* 6b. rt_host_os: leader exits while short-lived grandchild runs -> reaped false until grandchild exits. */
    {
        char pidfile[512];
        snprintf(pidfile, sizeof(pidfile), "%s/host_natural_gc_exit.txt", tmpdir);
        const char* script =
            "import os, subprocess, sys\n"
            "gc_code = (\n"
            "    'import os, sys, time\\n'\n"
            "    'with open(sys.argv[1], \"w\") as f:\\n'\n"
            "    '    f.write(f\"{sys.argv[2]} {os.getpgrp()} {os.getpid()}\\\\n\")\\n'\n"
            "    'time.sleep(0.25)\\n'\n"
            ")\n"
            "subprocess.Popen([sys.executable, '-c', gc_code, sys.argv[1], str(os.getpid())])\n";
        char* cargv[] = { (char*)py, "-c", (char*)script, pidfile, NULL };
        intptr_t child = kova_pal_host_spawn(py, NULL, (uintptr_t)cargv, (uintptr_t)host_env, 1);
        assert(child > 0);

        char line[128];
        wait_file_line(pidfile, line, sizeof(line), 3000);
        long cpid = 0, cpgid = 0, gcpid = 0;
        assert(sscanf(line, "%ld %ld %ld", &cpid, &cpgid, &gcpid) == 3);
        assert(cpid == (long)child && cpgid == cpid);

        /* While grandchild is alive, kova_pal_host_reaped must return false (keeping leader pinned). */
        assert(!kova_pal_host_reaped(child));

        /* Once grandchild finishes naturally, kova_pal_host_reaped must reap leader and return true. */
        bool reaped = false;
        for (int i = 0; i < 150; ++i) {
            if (kova_pal_host_reaped(child)) {
                reaped = true;
                break;
            }
            sleep_ms(10);
        }
        assert(reaped);
        assert(wait_pid_gone((pid_t)gcpid, 1500));
    }

    /* 7. kova_pal_process_start failure path closes read-end pipe FDs internally. */
    {
        int fd_before = open("/dev/null", O_RDONLY);
        assert(fd_before >= 0);
        close(fd_before);

        const char* bad_argv[] = { "/nonexistent/kova_r39_missing_binary", NULL };
        for (int i = 0; i < 4; ++i) {
            process_t proc;
            memset(&proc, 0, sizeof(proc));
            assert(!kova_pal_process_start(&proc, bad_argv, NULL, NULL));
            assert(proc.readers[0] == -1);
            assert(proc.readers[1] == -1);
            kova_pal_process_close_reader(&proc, 0, NULL);
            kova_pal_process_close_reader(&proc, 1, NULL);
            kova_pal_process_release(&proc);
        }

        int fd_after = open("/dev/null", O_RDONLY);
        assert(fd_after >= 0);
        close(fd_after);
        assert(fd_after == fd_before);
    }

    printf("POSIX_PROCESS_TREE_OK\n");
    return 0;
}
"""


WINDOWS_PROCESS_TREE_HARNESS_C = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kova_pal_debug_os.c"
#include "rt_host_os.c"

__PAL_OS_WINDOWS_STUBS__

static char* resolve_env_utf8(const wchar_t* var_name, int argc, char** argv, int fallback_idx) {
    DWORD needed = GetEnvironmentVariableW(var_name, NULL, 0);
    if (needed > 0) {
        wchar_t* wide = (wchar_t*)malloc((size_t)needed * sizeof(wchar_t));
        assert(wide != NULL);
        DWORD written = GetEnvironmentVariableW(var_name, wide, needed);
        assert(written > 0 && written < needed);
        int utf8_len = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, wide, -1, NULL, 0, NULL, NULL);
        assert(utf8_len > 0);
        char* utf8 = (char*)malloc((size_t)utf8_len);
        assert(utf8 != NULL);
        int converted = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, wide, -1, utf8, utf8_len, NULL, NULL);
        assert(converted == utf8_len);
        free(wide);
        return utf8;
    }
    assert(argc > fallback_idx);
    size_t len = strlen(argv[fallback_idx]) + 1;
    char* copy = (char*)malloc(len);
    assert(copy != NULL);
    memcpy(copy, argv[fallback_idx], len);
    return copy;
}

static char* quote_win_arg(const char* src) {
    size_t len = strlen(src);
    char* out = (char*)malloc(len * 2 + 4);
    assert(out != NULL);
    size_t at = 0;
    out[at++] = '"';
    for (size_t i = 0; i < len;) {
        size_t slashes = 0;
        while (i < len && src[i] == '\\') {
            slashes++;
            i++;
        }
        if (i == len) {
            for (size_t s = 0; s < slashes * 2; ++s) out[at++] = '\\';
        } else if (src[i] == '"') {
            for (size_t s = 0; s < slashes * 2 + 1; ++s) out[at++] = '\\';
            out[at++] = '"';
            i++;
        } else {
            for (size_t s = 0; s < slashes; ++s) out[at++] = '\\';
            out[at++] = src[i++];
        }
    }
    out[at++] = '"';
    out[at] = '\0';
    return out;
}

static size_t pack_argv3(uint8_t* dst, const char* a0, const char* a1, const char* a2) {
    size_t off = 0;
    const char* items[3] = { a0, a1, a2 };
    for (int i = 0; i < 3; ++i) {
        size_t n = strlen(items[i]) + 1;
        memcpy(dst + off, items[i], n);
        off += n;
    }
    return off;
}

static bool wait_win_pid_gone(DWORD pid, DWORD max_ms) {
    HANDLE h = OpenProcess(SYNCHRONIZE, FALSE, pid);
    if (!h) return true;
    DWORD rc = WaitForSingleObject(h, max_ms);
    CloseHandle(h);
    return rc == WAIT_OBJECT_0;
}

static void wait_win_file_line(const char* utf8_path, char* line, size_t cap, DWORD max_ms) {
    wchar_t* wpath = process_widen(utf8_path);
    assert(wpath != NULL);
    DWORD waited = 0;
    line[0] = '\0';
    while (waited < max_ms) {
        FILE* f = _wfopen(wpath, L"r");
        if (f) {
            if (fgets(line, (int)cap, f) && strchr(line, '\n')) {
                fclose(f);
                free(wpath);
                return;
            }
            fclose(f);
        }
        Sleep(10);
        waited += 10;
    }
    free(wpath);
}

int main(int argc, char** argv) {
    char* py_owned = resolve_env_utf8(L"KOVA_TEST_PYTHON_EXE", argc, argv, 1);
    char* tmpdir_owned = resolve_env_utf8(L"KOVA_TEST_TMPDIR", argc, argv, 2);
    const char* py = py_owned;
    const char* tmpdir = tmpdir_owned;
    char* empty_env[] = { NULL };
    uintptr_t host_env = _environ ? (uintptr_t)_environ : (uintptr_t)empty_env;

    DWORD handles_before = 0;
    assert(GetProcessHandleCount(GetCurrentProcess(), &handles_before));

    /* 1. kova_rt_process_run_ext: grandchild inside Job Object is killed on timeout. */
    {
        uint8_t packed[4096];
        const char* script =
            "import subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "sys.stdout.write(f'{gc.pid}\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            0u, NULL, 0,
            65536, INT64_C(600000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_timed_out(handle) == 1);
        int64_t out_len = kova_rt_process_result_len(handle, 0);
        assert(out_len > 0);
        char line[64];
        size_t copy_len = (size_t)out_len < sizeof(line) - 1 ? (size_t)out_len : sizeof(line) - 1;
        memcpy(line, ((const kova_rt_proc_result_t*)(intptr_t)handle)->streams[0], copy_len);
        line[copy_len] = '\0';
        kova_rt_process_result_destroy(handle);

        unsigned long gcpid = 0;
        assert(sscanf(line, "%lu", &gcpid) == 1 && gcpid > 0);
        assert(wait_win_pid_gone((DWORD)gcpid, 2000));
    }

    /* 2. kova_rt_process_run_ext: normal exit code preserved. */
    {
        uint8_t packed[4096];
        size_t plen = pack_argv3(packed, py, "-c", "import sys; sys.exit(42)");
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            0u, NULL, 0,
            65536, INT64_C(10000000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_timed_out(handle) == 0);
        assert(kova_rt_process_result_exit_code(handle) == 42);
        kova_rt_process_result_destroy(handle);
    }

    /* 3. kova_pal_process_start / kill / reap / release: terminates grandchild in Job Object. */
    {
        const char* script =
            "import subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "sys.stdout.write(f'{gc.pid}\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n";
        const char* cargv[] = { py, "-c", script, NULL };
        process_t proc;
        memset(&proc, 0, sizeof(proc));
        assert(kova_pal_process_start(&proc, cargv, NULL, NULL));

        char line[64];
        size_t used = 0;
        DWORD waited = 0;
        while (waited < 3000) {
            int32_t n = kova_pal_process_read(&proc, 0, (uint8_t*)line + used, sizeof(line) - 1 - used);
            if (n > 0) {
                used += (size_t)n;
                line[used] = '\0';
                if (strchr(line, '\n')) break;
            }
            Sleep(10);
            waited += 10;
        }
        assert(used > 0);
        unsigned long gcpid = 0;
        assert(sscanf(line, "%lu", &gcpid) == 1 && gcpid > 0);

        kova_pal_process_kill(&proc);
        kova_pal_process_reap(&proc);
        kova_pal_process_close_reader(&proc, 0, NULL);
        kova_pal_process_close_reader(&proc, 1, NULL);
        kova_pal_process_release(&proc);

        assert(wait_win_pid_gone((DWORD)gcpid, 2000));
    }

    /* 4. kova_pal_host_spawn + kova_pal_host_wait: normal exit code 42 preserved. */
    {
        char* qpy = quote_win_arg(py);
        char* qcode = quote_win_arg("import sys; sys.exit(42)");
        const char* cargv[] = { qpy, "-c", qcode, NULL };
        intptr_t child = kova_pal_host_spawn(py, NULL, (uintptr_t)cargv, host_env, 1);
        free(qpy);
        free(qcode);
        assert(child > 0);
        assert(kova_pal_host_wait(child) == 42);
    }

    /* 5. kova_pal_host_spawn + kova_pal_host_stop(child, true): kills grandchild via Job Object. */
    {
        char pidfile[1024];
        snprintf(pidfile, sizeof(pidfile), "%s\\win_host_tree.txt", tmpdir);
        const char* script =
            "import subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "with open(sys.argv[1], 'w') as f:\n"
            "    f.write(f'{gc.pid}\\n')\n"
            "time.sleep(60)\n";
        char* qpy = quote_win_arg(py);
        char* qcode = quote_win_arg(script);
        char* qpf = quote_win_arg(pidfile);
        const char* cargv[] = { qpy, "-c", qcode, qpf, NULL };
        intptr_t child = kova_pal_host_spawn(py, NULL, (uintptr_t)cargv, host_env, 1);
        free(qpy);
        free(qcode);
        free(qpf);
        assert(child > 0);

        char line[64];
        wait_win_file_line(pidfile, line, sizeof(line), 3000);
        unsigned long gcpid = 0;
        assert(sscanf(line, "%lu", &gcpid) == 1 && gcpid > 0);

        kova_pal_host_stop(child, true);
        assert(wait_win_pid_gone((DWORD)gcpid, 2000));
    }

    /* 6. kova_pal_host_spawn(mode=2) + kova_pal_host_reap: background child survives handle close. */
    {
        char pidfile[1024];
        snprintf(pidfile, sizeof(pidfile), "%s\\win_host_bg.txt", tmpdir);
        const char* script =
            "import os, sys, time\n"
            "with open(sys.argv[1], 'w') as f:\n"
            "    f.write(f'{os.getpid()}\\n')\n"
            "time.sleep(60)\n";
        char* qpy = quote_win_arg(py);
        char* qcode = quote_win_arg(script);
        char* qpf = quote_win_arg(pidfile);
        const char* cargv[] = { qpy, "-c", qcode, qpf, NULL };
        intptr_t child = kova_pal_host_spawn(py, NULL, (uintptr_t)cargv, host_env, 2);
        free(qpy);
        free(qcode);
        free(qpf);
        assert(child > 0);

        char line[64];
        wait_win_file_line(pidfile, line, sizeof(line), 3000);
        unsigned long bgpid = 0;
        assert(sscanf(line, "%lu", &bgpid) == 1 && bgpid > 0);

        kova_pal_host_reap(child);
        Sleep(150);

        HANDLE bg_handle = OpenProcess(SYNCHRONIZE | PROCESS_TERMINATE, FALSE, (DWORD)bgpid);
        assert(bg_handle != NULL);
        assert(WaitForSingleObject(bg_handle, 0) == WAIT_TIMEOUT);
        TerminateProcess(bg_handle, 0);
        WaitForSingleObject(bg_handle, 2000);
        CloseHandle(bg_handle);
    }

    /* 7. kova_pal_process_start failure path closes read-end pipe handles internally. */
    {
        const char* bad_argv[] = { "C:\\nonexistent\\kova_r39_missing_binary.exe", NULL };
        process_t proc;
        memset(&proc, 0, sizeof(proc));
        assert(!kova_pal_process_start(&proc, bad_argv, NULL, NULL));
        assert(proc.readers[0] == NULL);
        assert(proc.readers[1] == NULL);
        kova_pal_process_close_reader(&proc, 0, NULL);
        kova_pal_process_close_reader(&proc, 1, NULL);
        kova_pal_process_release(&proc);
    }

    DWORD handles_after = 0;
    assert(GetProcessHandleCount(GetCurrentProcess(), &handles_after));
    assert(handles_after <= handles_before + 4);

    free(py_owned);
    free(tmpdir_owned);
    printf("WINDOWS_PROCESS_TREE_OK\n");
    return 0;
}
"""


class R39ProcessTreeCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(
            prefix="r39-proc-tree-", dir="/tmp" if os.name != "nt" else None
        )
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_source_contracts_and_balanced_guards(self) -> None:
        pal_text = PAL_OS_C.read_text(encoding="utf-8")
        host_text = HOST_OS_C.read_text(encoding="utf-8")

        _check_balanced_ifdefs(pal_text, str(PAL_OS_C))
        _check_balanced_ifdefs(host_text, str(HOST_OS_C))

        for label, text in (("kova_pal_debug_os.c", pal_text), ("rt_host_os.c", host_text)):
            for token in (
                "POSIX_SPAWN_SETPGROUP",
                "posix_spawnattr_setpgroup",
                "kill(-pid, sig)",
                "EINTR",
                "ESRCH",
                "CreateJobObjectW",
                "SetInformationJobObject",
                "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
                "AssignProcessToJobObject",
                "TerminateJobObject",
                "CREATE_SUSPENDED",
                "ResumeThread",
            ):
                self.assertIn(token, text, f"missing {token} in {label}")

    def test_posix_kill_eintr_and_esrch_fallback(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX kill mock harness runs on Linux/macOS")
        cc = _find_c_compiler()
        if not cc:
            self.skipTest("No C compiler found on host")

        src = self.root / "posix_kill_mock.c"
        exe = self.root / "posix_kill_mock"
        obj = self.root / "posix_kill_mock.obj"
        src.write_text(
            POSIX_KILL_MOCK_HARNESS_C.replace("__HOST_OS_STUBS__", HOST_OS_STUBS_C),
            encoding="utf-8",
        )

        cmd = _build_compile_cmd(cc, src, exe, obj)
        subprocess.run(cmd, cwd=self.root, check=True, capture_output=True, text=True, timeout=30)
        proc = subprocess.run([str(exe)], cwd=self.root, check=True, capture_output=True, text=True, timeout=15)
        self.assertIn("POSIX_KILL_MOCK_OK", proc.stdout)

    def test_posix_grandchild_timeout_and_stop_cleanup(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX process-tree harness runs on Linux/macOS")
        cc = _find_c_compiler()
        if not cc:
            self.skipTest("No C compiler found on host")

        src = self.root / "posix_tree_harness.c"
        exe = self.root / "posix_tree_harness"
        obj = self.root / "posix_tree_harness.obj"
        src.write_text(
            POSIX_PROCESS_TREE_HARNESS_C.replace("__PAL_OS_POSIX_STUBS__", PAL_OS_POSIX_STUBS_C),
            encoding="utf-8",
        )

        cmd = _build_compile_cmd(cc, src, exe, obj)
        subprocess.run(cmd, cwd=self.root, check=True, capture_output=True, text=True, timeout=30)
        proc = subprocess.run(
            [str(exe), sys.executable, str(self.root)],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertIn("POSIX_PROCESS_TREE_OK", proc.stdout)

    def test_windows_job_object_grandchild_cleanup_and_handles(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows Job Object harness runs on Windows")
        cc = _find_c_compiler()
        if not cc:
            self.skipTest("No C compiler found on host")

        src = self.root / "win_tree_harness.c"
        exe = self.root / "win_tree_harness.exe"
        obj = self.root / "win_tree_harness.obj"
        src.write_text(
            WINDOWS_PROCESS_TREE_HARNESS_C.replace("__PAL_OS_WINDOWS_STUBS__", PAL_OS_WINDOWS_STUBS_C),
            encoding="utf-8",
        )

        cmd = _build_compile_cmd(cc, src, exe, obj)
        subprocess.run(cmd, cwd=self.root, check=True, capture_output=True, text=True, timeout=30)
        env = dict(os.environ)
        env["KOVA_TEST_PYTHON_EXE"] = sys.executable
        env["KOVA_TEST_TMPDIR"] = str(self.root)
        proc = subprocess.run(
            [str(exe), sys.executable, str(self.root)],
            cwd=self.root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertIn("WINDOWS_PROCESS_TREE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
