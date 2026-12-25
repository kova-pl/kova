"""R36-B PR-02: Isolated native harness tests for kova_rt_process_run_ext lifecycle & Windows concurrent stdin."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PAL_OS_C = ROOT / "runtime" / "native" / "kova_pal_debug_os.c"
RUNTIME_ABI_INC = ROOT / "runtime" / "abi" / "include"
RUNTIME_NATIVE_INC = ROOT / "runtime" / "native"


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


HOST_OS_STANDALONE_STUBS_C = r"""
/* Minimal runtime stubs required by rt_host_os.c. */
void keel_rt_domain_shutdown(void) {}
int64_t keel_argc(void) { return 0; }
const char* keel_argv(int64_t idx) { (void)idx; return ""; }
char* keel_rt_alloc_cstr(size_t len) { return calloc(len + 1, 1); }
int keel_rt_host_setenv(const char* name, const char* value) { (void)name; (void)value; return 0; }
"""

_PAL_OS_EXT_COMMON_STUBS_C = r"""
bool keel_cancel_is_canceled(const keel_cancel_state_t* cs) { (void)cs; return false; }
keel_cancel_subscription_t* keel_cancel_subscribe(keel_cancel_state_t* cs,
                                                  keel_cancel_notify_fn notify, void* arg) {
    (void)cs; (void)notify; (void)arg;
    return NULL;
}
void keel_cancel_unsubscribe(keel_cancel_subscription_t* subscription) { (void)subscription; }
void* kova_offload_default_pool(void) { return NULL; }
int32_t kova_offload_arm_async(void* pool, void* callback, void* arg, void* cancel,
                               bool wait_admission, void* notify_cb, void* notify_ctx,
                               void** out_job) {
    (void)pool; (void)callback; (void)arg; (void)cancel;
    (void)wait_admission; (void)notify_cb; (void)notify_ctx;
    if (out_job) *out_job = NULL;
    return 10;
}
bool kova_offload_release_async_detached(void* job) { (void)job; return false; }
int64_t keel_sync_completion_create(void) { return 0; }
void keel_sync_completion_complete(int64_t completion) { (void)completion; }
void keel_sync_completion_destroy(int64_t completion) { (void)completion; }
"""

PAL_OS_POSIX_STANDALONE_STUBS_C = r"""
/* Minimal runtime stubs for standalone kova_pal_debug_os.c + rt_host_os.c POSIX harnesses. */
typedef keel_process_output_t kova_pal_process_output_t;
int64_t keel_bytes_capacity(int64_t handle) { (void)handle; return 0; }
char* keel_bytes_data(int64_t handle) { (void)handle; return NULL; }
void keel_bytes_commit(int64_t handle, int64_t len) { (void)handle; (void)len; }
void keel_carrier_copy_stack_bounds(keel_machine_ctx_t* ctx) { (void)ctx; }
int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) {
    return fn ? fn(arg) : 0;
}
keel_io_err_t keel_reactor_close_fd(keel_reactor_t* reactor, intptr_t fd) {
    (void)reactor;
    if (fd >= 0) close((int)fd);
    return KEEL_IO_OK;
}
void keel_rt_set_args(int argc, char** argv) { (void)argc; (void)argv; }
keel_os_thread_id_t keel_os_thread_id(void) { return (keel_os_thread_id_t)0; }
uint32_t kova_debug_publish_image(const char* name, uint64_t base, uint64_t size, uint64_t slide,
                                  const char* build_id, uint32_t flags) {
    (void)name; (void)base; (void)size; (void)slide; (void)build_id; (void)flags;
    return 0;
}
uint64_t keel_monotonic_now_ns(void) { return kova_rt_proc_now_ns(); }
""" + _PAL_OS_EXT_COMMON_STUBS_C + HOST_OS_STANDALONE_STUBS_C

PAL_OS_WINDOWS_STANDALONE_STUBS_C = r"""
/* Minimal runtime stubs for standalone kova_pal_debug_os.c + rt_host_os.c Windows harnesses. */
int64_t keel_bytes_capacity(int64_t handle) { (void)handle; return 0; }
char* keel_bytes_data(int64_t handle) { (void)handle; return NULL; }
void keel_bytes_commit(int64_t handle, int64_t len) { (void)handle; (void)len; }
void keel_carrier_copy_stack_bounds(keel_machine_ctx_t* ctx) { (void)ctx; }
int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) {
    return fn ? fn(arg) : 0;
}
keel_io_err_t keel_reactor_close_fd(keel_reactor_t* reactor, intptr_t fd) {
    (void)reactor; (void)fd;
    return KEEL_IO_OK;
}
void keel_rt_set_args(int argc, char** argv) { (void)argc; (void)argv; }
keel_os_thread_id_t keel_os_thread_id(void) { return (keel_os_thread_id_t)0; }
uint32_t kova_debug_publish_image(const char* name, uint64_t base, uint64_t size, uint64_t slide,
                                  const char* build_id, uint32_t flags) {
    (void)name; (void)base; (void)size; (void)slide; (void)build_id; (void)flags;
    return 0;
}
uint64_t keel_monotonic_now_ns(void) { return GetTickCount64() * UINT64_C(1000000); }
""" + _PAL_OS_EXT_COMMON_STUBS_C + HOST_OS_STANDALONE_STUBS_C


POSIX_MOCK_HARNESS_C = r"""
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "kova/runtime/rt_os_crypto.h"
#include "kova/runtime/rt_debug.h"
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_conc.h"
#include "rt_atomic.h"
#include "kova_pal_debug_os.h"

#include <assert.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <spawn.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include "kova/runtime/rt_host_os.h"
#include <dirent.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <crt_externs.h>
#include <libproc.h>
#include <mach/mach.h>
#include <mach-o/dyld.h>
#include <mach-o/getsect.h>
#include <mach-o/loader.h>
#elif defined(__linux__)
#include "kova/runtime/rt_obs_stub.h"
#include <link.h>
#include <sys/auxv.h>
#include <sys/random.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#endif

/* Minimal runtime stubs for symbols referenced elsewhere in kova_pal_debug_os.c. */
int64_t keel_bytes_capacity(int64_t handle) { (void)handle; return 0; }
char* keel_bytes_data(int64_t handle) { (void)handle; return NULL; }
void keel_bytes_commit(int64_t handle, int64_t len) { (void)handle; (void)len; }
void keel_carrier_copy_stack_bounds(keel_machine_ctx_t* ctx) { (void)ctx; }
int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) {
    return fn ? fn(arg) : 0;
}
keel_io_err_t keel_reactor_close_fd(keel_reactor_t* reactor, intptr_t fd) {
    (void)reactor;
    if (fd >= 0) close((int)fd);
    return KEEL_IO_OK;
}
void keel_rt_set_args(int argc, char** argv) { (void)argc; (void)argv; }
keel_os_thread_id_t keel_os_thread_id(void) { return (keel_os_thread_id_t)0; }
uint32_t kova_debug_publish_image(const char* name, uint64_t base, uint64_t size, uint64_t slide,
                                  const char* build_id, uint32_t flags) {
    (void)name; (void)base; (void)size; (void)slide; (void)build_id; (void)flags;
    return 0;
}

/* Mock state controlling simulated POSIX syscalls. */
typedef enum {
    SCENARIO_REAPED_THEN_DRAIN = 0,
    SCENARIO_ECHILD = 1,
    SCENARIO_OOM_AFTER_REAP = 2,
    SCENARIO_POLL_ERR_AFTER_REAP = 3,
    SCENARIO_POLL_ERR_WHILE_RUNNING = 4,
    SCENARIO_OOM_WHILE_RUNNING = 5,
    SCENARIO_TIMEOUT_AFTER_REAP = 6,
    SCENARIO_TIMEOUT_WHILE_RUNNING = 7,
    SCENARIO_TIMEOUT_THEN_POLL_ERR_BEFORE_REAP = 8,
    SCENARIO_CANCEL_BEFORE_SPAWN = 9,
    SCENARIO_CANCEL_DURING_POLL = 10,
    SCENARIO_CANCEL_DEADLINE_DURING_SLEEP = 11,
    SCENARIO_CANCEL_AFTER_CHILD_EXIT = 12,
    SCENARIO_CMD_DEADLINE_BEFORE_CANCEL_DEADLINE = 13,
} mock_scenario_t;

typedef struct {
    mock_scenario_t scenario;
    pid_t fake_pid;
    int spawn_calls;
    short last_spawn_flags;
    pid_t last_spawn_pgroup;
    bool canceled;
    int waitid_calls;
    int waitpid_calls;
    int waitpid_wnohang_calls;
    int waitpid_blocking_calls;
    int kill_calls;
    int last_kill_sig;
    pid_t last_kill_pid;
    int poll_calls;
    int read_calls;
    int realloc_calls;
    bool fail_next_realloc;
    uint64_t fake_now_ns;
    bool child_exited;
    bool child_killed;
    bool child_reaped;
    int cancel_sub_calls;
    int cancel_unsub_calls;
    bool kill_pgroup_esrch;
    int kill_fallback_calls;
    void* offload_pool;
    bool offload_arm_fail;
    bool offload_release_detached;
    int offload_arm_calls;
    int offload_release_calls;
    int completion_create_calls;
    int completion_complete_calls;
    int completion_destroy_calls;
    int stdout_chunks_remaining;
} mock_state_t;

static mock_state_t g_mock;

static void mock_reset(mock_scenario_t scenario) {
    memset(&g_mock, 0, sizeof(g_mock));
    g_mock.scenario = scenario;
    g_mock.fake_pid = 42424;
    g_mock.fake_now_ns = UINT64_C(1000000000);
    g_mock.stdout_chunks_remaining = 2;
}

bool keel_cancel_is_canceled(const keel_cancel_state_t* cs) {
    return cs != NULL && g_mock.canceled;
}

keel_cancel_subscription_t* keel_cancel_subscribe(keel_cancel_state_t* cs,
                                                  keel_cancel_notify_fn notify, void* arg) {
    g_mock.cancel_sub_calls++;
    if (!cs) return NULL;
    if (g_mock.canceled) {
        if (notify) notify(arg);
        return NULL;
    }
    return (keel_cancel_subscription_t*)(uintptr_t)0x1;
}

void keel_cancel_unsubscribe(keel_cancel_subscription_t* subscription) {
    if (subscription) g_mock.cancel_unsub_calls++;
}

void* kova_offload_default_pool(void) {
    return g_mock.offload_pool;
}

int32_t kova_offload_arm_async(void* pool, void* callback, void* arg, void* cancel,
                               bool wait_admission, void* notify_cb, void* notify_ctx,
                               void** out_job) {
    (void)pool; (void)callback; (void)arg; (void)cancel;
    (void)wait_admission; (void)notify_cb; (void)notify_ctx;
    g_mock.offload_arm_calls++;
    if (g_mock.offload_arm_fail) {
        if (out_job) *out_job = NULL;
        return 10;
    }
    if (out_job) *out_job = (void*)(uintptr_t)0x5555;
    return 0;
}

bool kova_offload_release_async_detached(void* job) {
    (void)job;
    g_mock.offload_release_calls++;
    return g_mock.offload_release_detached;
}

int64_t keel_sync_completion_create(void) {
    g_mock.completion_create_calls++;
    return 0x7777;
}

void keel_sync_completion_complete(int64_t completion) {
    (void)completion;
    g_mock.completion_complete_calls++;
}

void keel_sync_completion_destroy(int64_t completion) {
    if (completion) g_mock.completion_destroy_calls++;
}

static int mock_posix_spawnp(pid_t* pid, const char* file,
                             const posix_spawn_file_actions_t* actions,
                             const posix_spawnattr_t* attrp,
                             char* const argv[], char* const envp[]) {
    (void)file; (void)actions; (void)argv; (void)envp;
    g_mock.spawn_calls++;
    if (attrp) {
        (void)posix_spawnattr_getflags(attrp, &g_mock.last_spawn_flags);
        (void)posix_spawnattr_getpgroup(attrp, &g_mock.last_spawn_pgroup);
    }
    *pid = g_mock.fake_pid;
    return 0;
}

static int mock_kill(pid_t pid, int sig) {
    g_mock.kill_calls++;
    g_mock.last_kill_pid = pid;
    g_mock.last_kill_sig = sig;
    if (g_mock.kill_pgroup_esrch && pid < 0) {
        errno = ESRCH;
        return -1;
    }
    if (pid > 0) {
        g_mock.kill_fallback_calls++;
    }
    g_mock.child_killed = true;
    return 0;
}

static int mock_waitid(idtype_t idtype, id_t id, siginfo_t* infop, int options) {
    assert(idtype == P_PID);
    assert(id == (id_t)g_mock.fake_pid);
    assert((options & (WEXITED | WNOHANG | WNOWAIT)) == (WEXITED | WNOHANG | WNOWAIT));
    g_mock.waitid_calls++;
    memset(infop, 0, sizeof(*infop));

    switch (g_mock.scenario) {
        case SCENARIO_REAPED_THEN_DRAIN:
        case SCENARIO_OOM_AFTER_REAP:
        case SCENARIO_POLL_ERR_AFTER_REAP:
        case SCENARIO_TIMEOUT_AFTER_REAP:
        case SCENARIO_CANCEL_AFTER_CHILD_EXIT:
            /* WNOWAIT reports exit without reaping child_reaped. */
            g_mock.child_exited = true;
            infop->si_pid = g_mock.fake_pid;
            return 0;

        case SCENARIO_ECHILD:
            errno = ECHILD;
            return -1;

        case SCENARIO_TIMEOUT_WHILE_RUNNING:
            if (g_mock.child_killed) {
                g_mock.child_exited = true;
                infop->si_pid = g_mock.fake_pid;
            }
            return 0;

        case SCENARIO_POLL_ERR_WHILE_RUNNING:
        case SCENARIO_OOM_WHILE_RUNNING:
        case SCENARIO_TIMEOUT_THEN_POLL_ERR_BEFORE_REAP:
        case SCENARIO_CANCEL_BEFORE_SPAWN:
        case SCENARIO_CANCEL_DURING_POLL:
        case SCENARIO_CANCEL_DEADLINE_DURING_SLEEP:
        case SCENARIO_CMD_DEADLINE_BEFORE_CANCEL_DEADLINE:
            return 0; /* Still running. */
    }
    return 0;
}

static pid_t mock_waitpid(pid_t pid, int* status, int options) {
    assert(pid == g_mock.fake_pid);
    g_mock.waitpid_calls++;
    if (options & WNOHANG) {
        g_mock.waitpid_wnohang_calls++;
    } else {
        g_mock.waitpid_blocking_calls++;
    }
    assert((options & WNOHANG) == 0);
    assert(!g_mock.child_reaped);

    switch (g_mock.scenario) {
        case SCENARIO_REAPED_THEN_DRAIN:
            g_mock.child_reaped = true;
            if (status) *status = (0 << 8); /* WIFEXITED, exit status 0 */
            return pid;

        case SCENARIO_OOM_AFTER_REAP:
        case SCENARIO_POLL_ERR_AFTER_REAP:
        case SCENARIO_TIMEOUT_AFTER_REAP:
        case SCENARIO_CANCEL_AFTER_CHILD_EXIT:
            assert(g_mock.child_killed);
            g_mock.child_reaped = true;
            if (status) *status = (0 << 8);
            return pid;

        case SCENARIO_ECHILD:
            errno = ECHILD;
            return -1;

        case SCENARIO_POLL_ERR_WHILE_RUNNING:
        case SCENARIO_OOM_WHILE_RUNNING:
        case SCENARIO_CANCEL_BEFORE_SPAWN:
        case SCENARIO_CANCEL_DURING_POLL:
        case SCENARIO_CANCEL_DEADLINE_DURING_SLEEP:
        case SCENARIO_TIMEOUT_WHILE_RUNNING:
        case SCENARIO_TIMEOUT_THEN_POLL_ERR_BEFORE_REAP:
        case SCENARIO_CMD_DEADLINE_BEFORE_CANCEL_DEADLINE:
            assert(g_mock.child_killed);
            g_mock.child_reaped = true;
            if (status) *status = SIGKILL; /* WIFSIGNALED(SIGKILL) */
            return pid;
    }
    return 0;
}

static int mock_clock_gettime(clockid_t clk_id, struct timespec* tp) {
    (void)clk_id;
    uint64_t ns = g_mock.fake_now_ns;
    tp->tv_sec = (time_t)(ns / UINT64_C(1000000000));
    tp->tv_nsec = (long)(ns % UINT64_C(1000000000));
    return 0;
}

static int mock_nanosleep(const struct timespec* req, struct timespec* rem) {
    (void)req; (void)rem;
    g_mock.fake_now_ns += UINT64_C(50000000);
    return 0;
}

static int mock_poll(struct pollfd* fds, nfds_t nfds, int timeout) {
    (void)timeout;
    g_mock.poll_calls++;

    if (g_mock.scenario == SCENARIO_POLL_ERR_AFTER_REAP ||
        g_mock.scenario == SCENARIO_POLL_ERR_WHILE_RUNNING) {
        errno = ENOMEM;
        return -1;
    }

    if (g_mock.scenario == SCENARIO_TIMEOUT_AFTER_REAP) {
        /* Advance clock past deadline while stdout pipe stays open (simulating grandchild). */
        g_mock.fake_now_ns += UINT64_C(100000000);
        return 0;
    }

    if (g_mock.scenario == SCENARIO_TIMEOUT_WHILE_RUNNING) {
        g_mock.fake_now_ns += UINT64_C(100000000);
        return 0;
    }

    if (g_mock.scenario == SCENARIO_CANCEL_DURING_POLL ||
        g_mock.scenario == SCENARIO_CANCEL_AFTER_CHILD_EXIT) {
        g_mock.canceled = true;
        return 0;
    }

    if (g_mock.scenario == SCENARIO_CMD_DEADLINE_BEFORE_CANCEL_DEADLINE) {
        g_mock.fake_now_ns += UINT64_C(60000000);
        return 0;
    }

    if (g_mock.scenario == SCENARIO_TIMEOUT_THEN_POLL_ERR_BEFORE_REAP) {
        if (!g_mock.child_killed) {
            g_mock.fake_now_ns += UINT64_C(100000000);
            return 0;
        }
        errno = ENOMEM;
        return -1;
    }

    /* Mark all monitored read fds as ready. */
    int ready = 0;
    for (nfds_t i = 0; i < nfds; ++i) {
        if (fds[i].events & POLLIN) {
            fds[i].revents = POLLIN;
            ready++;
        } else {
            fds[i].revents = 0;
        }
    }
    return ready;
}

static ssize_t mock_read(int fd, void* buf, size_t count) {
    (void)fd;
    g_mock.read_calls++;
    if (g_mock.scenario == SCENARIO_OOM_AFTER_REAP ||
        g_mock.scenario == SCENARIO_OOM_WHILE_RUNNING) {
        g_mock.fail_next_realloc = true;
        const char* msg = "oom-trigger-chunk";
        size_t len = strlen(msg);
        if (len > count) len = count;
        memcpy(buf, msg, len);
        return (ssize_t)len;
    }
    if (g_mock.scenario == SCENARIO_REAPED_THEN_DRAIN) {
        if (g_mock.stdout_chunks_remaining > 0) {
            g_mock.stdout_chunks_remaining--;
            const char* msg = "drained-";
            size_t len = strlen(msg);
            if (len > count) len = count;
            memcpy(buf, msg, len);
            return (ssize_t)len;
        }
        return 0; /* EOF */
    }
    return 0;
}

static void* mock_realloc(void* ptr, size_t size) {
    g_mock.realloc_calls++;
    if (g_mock.fail_next_realloc) {
        g_mock.fail_next_realloc = false;
        errno = ENOMEM;
        return NULL;
    }
    return realloc(ptr, size);
}

#define posix_spawnp mock_posix_spawnp
#define waitid mock_waitid
#define waitpid mock_waitpid
#define kill mock_kill
#define poll mock_poll
#define read mock_read
#define realloc mock_realloc
#define clock_gettime mock_clock_gettime
#define nanosleep mock_nanosleep

#include "kova_pal_debug_os.c"

#undef posix_spawnp
#undef waitid
#undef waitpid
#undef kill
#undef poll
#undef read
#undef realloc
#undef clock_gettime
#undef nanosleep

static int count_open_fds(void) {
    int count = 0;
    for (int fd = 3; fd < 256; ++fd) {
        if (fcntl(fd, F_GETFD) >= 0) {
            count++;
        }
    }
    return count;
}

static int32_t invoke_ext_full(uint32_t stdio_flags, int64_t timeout_ns,
                               uintptr_t cancel_handle, uint64_t cancel_deadline_ns,
                               int64_t* out_handle) {
    static const uint8_t packed_argv[] = "mock-bin\0";
    return kova_rt_process_run_ext_impl(
        packed_argv, sizeof(packed_argv), 1,
        "", NULL, 0, 0,
        stdio_flags, NULL, 0,
        65536, timeout_ns, cancel_handle, NULL, cancel_deadline_ns, out_handle);
}

static int32_t invoke_ext(int64_t timeout_ns, int64_t* out_handle) {
    return invoke_ext_full(0u, timeout_ns, 0, 0, out_handle);
}

int main(void) {
    /* 1. Normal exit (WNOWAIT) followed by stdout/stderr drain and single final reap: no kill, no fd leak. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_REAPED_THEN_DRAIN);
        int64_t handle = 0;
        int32_t rc = invoke_ext(0, &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(g_mock.kill_calls == 0);
        assert(g_mock.waitid_calls == 1);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(kova_rt_process_result_exit_code(handle) == 0);
        assert(kova_rt_process_result_timed_out(handle) == 0);
        assert(kova_rt_process_result_len(handle, 0) + kova_rt_process_result_len(handle, 1) == 16);
        kova_rt_process_result_destroy(handle);
        assert(count_open_fds() == fds_before);
    }

    /* 2. ECHILD does not trigger kill or repeat waitpid; resources freed cleanly. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_ECHILD);
        int64_t handle = 0;
        int32_t rc = invoke_ext(0, &handle);
        assert(rc == -1);
        assert(handle == 0);
        assert(g_mock.kill_calls == 0);
        assert(g_mock.waitid_calls == 1);
        assert(g_mock.waitpid_calls == 0);
        assert(count_open_fds() == fds_before);
    }

    /* 3. OOM during drain after leader exited (unreaped): kills process group, reaps once, no fd leak. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_OOM_AFTER_REAP);
        int64_t handle = 0;
        int32_t rc = invoke_ext(0, &handle);
        assert(rc == -1);
        assert(handle == 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(count_open_fds() == fds_before);
    }

    /* 4. poll() failure during drain after leader exited (unreaped): kills process group, reaps once, no fd leak. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_POLL_ERR_AFTER_REAP);
        int64_t handle = 0;
        int32_t rc = invoke_ext(0, &handle);
        assert(rc == -1);
        assert(handle == 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(count_open_fds() == fds_before);
    }

    /* 5. poll() failure while child is still running: must SIGKILL and blocking waitpid. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_POLL_ERR_WHILE_RUNNING);
        int64_t handle = 0;
        int32_t rc = invoke_ext(0, &handle);
        assert(rc == -1);
        assert(handle == 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.last_kill_sig == SIGKILL);
        assert((g_mock.last_spawn_flags & POSIX_SPAWN_SETPGROUP) != 0);
        assert(g_mock.last_spawn_pgroup == 0);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(count_open_fds() == fds_before);
    }

    /* 6. OOM while child is still running: must SIGKILL and blocking waitpid. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_OOM_WHILE_RUNNING);
        int64_t handle = 0;
        int32_t rc = invoke_ext(0, &handle);
        assert(rc == -1);
        assert(handle == 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_sig == SIGKILL);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(count_open_fds() == fds_before);
    }

    /* 7. Timeout after leader exited while grandchild holds pipe: MUST kill(-pgid, SIGKILL) and reap once. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_TIMEOUT_AFTER_REAP);
        int64_t handle = 0;
        int32_t rc = invoke_ext(UINT64_C(50000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.last_kill_sig == SIGKILL);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(kova_rt_process_result_timed_out(handle) == 1);
        kova_rt_process_result_destroy(handle);
        assert(count_open_fds() == fds_before);
    }

    /* 8. Timeout while running: kills process group once, observes exit via waitid, reaps once in posix_done. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_TIMEOUT_WHILE_RUNNING);
        int64_t handle = 0;
        int32_t rc = invoke_ext(UINT64_C(50000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.last_kill_sig == SIGKILL);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(kova_rt_process_result_timed_out(handle) == 1);
        assert(kova_rt_process_result_signal(handle) == SIGKILL);
        kova_rt_process_result_destroy(handle);
        assert(count_open_fds() == fds_before);
    }

    /* 9. Timeout fires, then poll fails before WNOHANG reaps: cleanup still reaps child (no zombie). */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_TIMEOUT_THEN_POLL_ERR_BEFORE_REAP);
        int64_t handle = 0;
        int32_t rc = invoke_ext(UINT64_C(50000000), &handle);
        assert(rc == -1);
        assert(handle == 0);
        assert(g_mock.kill_calls >= 1);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(count_open_fds() == fds_before);
    }

    /* 10. Pre-canceled before spawn: returns -4 without spawning or leaking fds. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_CANCEL_BEFORE_SPAWN);
        g_mock.canceled = true;
        int64_t handle = 0;
        int32_t rc = invoke_ext_full(0u, 0, (uintptr_t)1, 0, &handle);
        assert(rc == -4);
        assert(handle == 0);
        assert(g_mock.spawn_calls == 0);
        assert(g_mock.kill_calls == 0);
        assert(count_open_fds() == fds_before);
    }

    /* 11. Canceled during poll: kills process group, reaps child, returns -4, no fd leak. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_CANCEL_DURING_POLL);
        int64_t handle = 0;
        int32_t rc = invoke_ext_full(0u, 0, (uintptr_t)1, 0, &handle);
        assert(rc == -4);
        assert(handle == 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.last_kill_sig == SIGKILL);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(count_open_fds() == fds_before);
    }

    /* 12. Cancel deadline fires during inherited-stdio sleep: kills process group, reaps, returns -4. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_CANCEL_DEADLINE_DURING_SLEEP);
        int64_t handle = 0;
        uint64_t cancel_dl = g_mock.fake_now_ns + UINT64_C(25000000);
        int32_t rc = invoke_ext_full(7u, 0, 0, cancel_dl, &handle);
        assert(rc == -4);
        assert(handle == 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.last_kill_sig == SIGKILL);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(count_open_fds() == fds_before);
    }

    /* 13. kova_rt_proc_append checks addition and multiplication overflow cleanly. */
    {
        kova_rt_proc_result_t fake_res;
        memset(&fake_res, 0, sizeof(fake_res));
        const uint8_t sample[8] = { 'a', 'b', 'c', 'd', 'e', 'f', 'g', 'h' };
        size_t rem = 100;
        fake_res.lens[0] = SIZE_MAX - 2;
        fake_res.caps[0] = SIZE_MAX;
        assert(!kova_rt_proc_append(&fake_res, 0, sample, 4, &rem));
        assert(fake_res.lens[0] == SIZE_MAX - 2);
        assert(rem == 100);

        memset(&fake_res, 0, sizeof(fake_res));
        fake_res.caps[0] = (SIZE_MAX / 2) + 1;
        fake_res.lens[0] = fake_res.caps[0];
        rem = 100;
        assert(!kova_rt_proc_append(&fake_res, 0, sample, 1, &rem));
        assert(fake_res.lens[0] == fake_res.caps[0]);
        assert(rem == 100);
    }

    /* 14. Cancel after leader exited while grandchild holds pipe: MUST kill(-pgid, SIGKILL) and reap once. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_CANCEL_AFTER_CHILD_EXIT);
        int64_t handle = 0;
        int32_t rc = invoke_ext_full(0u, 0, (uintptr_t)1, 0, &handle);
        assert(rc == -4);
        assert(handle == 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.last_kill_sig == SIGKILL);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(count_open_fds() == fds_before);
    }

    /* 15. cmd_deadline < cancel_deadline_ns: after timeout fires, crossing cancel_deadline returns -4 without busy spin. */
    {
        int fds_before = count_open_fds();
        mock_reset(SCENARIO_CMD_DEADLINE_BEFORE_CANCEL_DEADLINE);
        int64_t handle = 0;
        uint64_t cancel_dl = g_mock.fake_now_ns + UINT64_C(100000000);
        int32_t rc = invoke_ext_full(0u, INT64_C(50000000), 0, cancel_dl, &handle);
        assert(rc == -4);
        assert(handle == 0);
        assert(g_mock.kill_calls == 1);
        assert(g_mock.last_kill_pid == -g_mock.fake_pid);
        assert(g_mock.waitpid_blocking_calls == 1);
        assert(g_mock.child_reaped);
        assert(g_mock.poll_calls <= 4);
        assert(count_open_fds() == fds_before);
    }

    /* 16. Offload job lifecycle: QUEUED abort, RUNNING detach (no UAF), concurrent finish, arm fail, inline fallback, ESRCH fallback. */
    {
        int fds_before = count_open_fds();
        static const uint8_t packed_argv[] = "mock-bin\0";

        /* 16a. RUNNING detach: release_async_detached returns true -> caller must NOT free while worker runs. */
        mock_reset(SCENARIO_REAPED_THEN_DRAIN);
        g_mock.offload_pool = (void*)(uintptr_t)0x1234;
        g_mock.offload_release_detached = true;
        int64_t job = kova_rt_process_ext_job_create(
            packed_argv, sizeof(packed_argv), 1,
            "", NULL, 0, 0,
            0u, NULL, 0,
            65536, 0, (uintptr_t)1, 0);
        assert(job != 0);
        assert(kova_rt_process_ext_job_completion(job) == 0x7777);
        assert(g_mock.cancel_sub_calls == 1);
        assert(g_mock.offload_arm_calls == 1);
        int64_t handle = 0;
        int32_t trc = kova_rt_process_ext_job_take_and_release(job, 1, &handle);
        assert(trc == -4);
        assert(handle == 0);
        assert(g_mock.cancel_unsub_calls == 1);
        assert(g_mock.offload_release_calls == 1);
        assert(g_mock.completion_destroy_calls == 1);
        /* Worker finishes afterward on valid job memory, sees canceled + CALLER_DONE, and frees job. */
        int64_t wrc = kova_rt_process_ext_job_run((uintptr_t)job);
        assert(wrc == -4);
        assert(g_mock.spawn_calls == 0);
        assert(count_open_fds() == fds_before);

        /* 16b. QUEUED abort: release_async_detached returns false before worker runs -> caller frees immediately (no leak). */
        mock_reset(SCENARIO_REAPED_THEN_DRAIN);
        g_mock.offload_pool = (void*)(uintptr_t)0x1234;
        g_mock.offload_release_detached = false;
        job = kova_rt_process_ext_job_create(
            packed_argv, sizeof(packed_argv), 1,
            "", NULL, 0, 0,
            0u, NULL, 0,
            65536, 0, (uintptr_t)1, 0);
        assert(job != 0);
        trc = kova_rt_process_ext_job_take_and_release(job, 0, NULL);
        assert(trc == -1);
        assert(g_mock.cancel_unsub_calls == 1);
        assert(g_mock.offload_release_calls == 1);
        assert(g_mock.completion_destroy_calls == 1);
        assert(count_open_fds() == fds_before);

        /* 16b2. QUEUED cancel: canceled while still QUEUED -> returns -4 (ProcessErr.Canceled) and frees job. */
        mock_reset(SCENARIO_REAPED_THEN_DRAIN);
        g_mock.offload_pool = (void*)(uintptr_t)0x1234;
        g_mock.offload_release_detached = false;
        job = kova_rt_process_ext_job_create(
            packed_argv, sizeof(packed_argv), 1,
            "", NULL, 0, 0,
            0u, NULL, 0,
            65536, 0, (uintptr_t)1, 0);
        assert(job != 0);
        kova_rt_process_ext_job_cancel(job);
        trc = kova_rt_process_ext_job_take_and_release(job, 1, &handle);
        assert(trc == -4);
        assert(handle == 0);
        assert(g_mock.cancel_unsub_calls == 1);
        assert(g_mock.offload_release_calls == 1);
        assert(g_mock.completion_destroy_calls == 1);
        assert(count_open_fds() == fds_before);

        /* 16c. Normal DONE completion: worker finishes first, release returns false, caller takes handle and frees job. */
        mock_reset(SCENARIO_REAPED_THEN_DRAIN);
        g_mock.offload_pool = (void*)(uintptr_t)0x1234;
        g_mock.offload_release_detached = false;
        job = kova_rt_process_ext_job_create(
            packed_argv, sizeof(packed_argv), 1,
            "", NULL, 0, 0,
            0u, NULL, 0,
            65536, 0, (uintptr_t)1, 0);
        assert(job != 0);
        wrc = kova_rt_process_ext_job_run((uintptr_t)job);
        assert(wrc == 0);
        handle = 0;
        trc = kova_rt_process_ext_job_take_and_release(job, 1, &handle);
        assert(trc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_exit_code(handle) == 0);
        kova_rt_process_result_destroy(handle);
        assert(g_mock.completion_destroy_calls == 1);
        assert(count_open_fds() == fds_before);

        /* 16d. Concurrent race: release returns detached==true after worker set WORKER_DONE -> caller frees once. */
        mock_reset(SCENARIO_REAPED_THEN_DRAIN);
        g_mock.offload_pool = (void*)(uintptr_t)0x1234;
        g_mock.offload_release_detached = true;
        job = kova_rt_process_ext_job_create(
            packed_argv, sizeof(packed_argv), 1,
            "", NULL, 0, 0,
            0u, NULL, 0,
            65536, 0, (uintptr_t)1, 0);
        assert(job != 0);
        wrc = kova_rt_process_ext_job_run((uintptr_t)job);
        assert(wrc == 0);
        handle = 0;
        trc = kova_rt_process_ext_job_take_and_release(job, 1, &handle);
        assert(trc == 0);
        assert(handle != 0);
        kova_rt_process_result_destroy(handle);
        assert(g_mock.completion_destroy_calls == 1);
        assert(count_open_fds() == fds_before);

        /* 16e. Offload arm failure: returns 0 and cleans up sub + completion without leak. */
        mock_reset(SCENARIO_REAPED_THEN_DRAIN);
        g_mock.offload_pool = (void*)(uintptr_t)0x1234;
        g_mock.offload_arm_fail = true;
        job = kova_rt_process_ext_job_create(
            packed_argv, sizeof(packed_argv), 1,
            "", NULL, 0, 0,
            0u, NULL, 0,
            65536, 0, (uintptr_t)1, 0);
        assert(job == 0);
        assert(g_mock.cancel_sub_calls == 1);
        assert(g_mock.cancel_unsub_calls == 1);
        assert(g_mock.completion_create_calls == 1);
        assert(g_mock.completion_destroy_calls == 1);

        /* 16f. Inline fallback when no offload pool: runs synchronously, completion == 0, delivers handle. */
        mock_reset(SCENARIO_REAPED_THEN_DRAIN);
        g_mock.offload_pool = NULL;
        job = kova_rt_process_ext_job_create(
            packed_argv, sizeof(packed_argv), 1,
            "", NULL, 0, 0,
            0u, NULL, 0,
            65536, 0, (uintptr_t)1, 0);
        assert(job != 0);
        assert(kova_rt_process_ext_job_completion(job) == 0);
        handle = 0;
        trc = kova_rt_process_ext_job_take_and_release(job, 1, &handle);
        assert(trc == 0);
        assert(handle != 0);
        kova_rt_process_result_destroy(handle);
        assert(count_open_fds() == fds_before);

        /* 16g. ESRCH fallback: kill(-pid) -> ESRCH falls back to kill(pid, SIGKILL). */
        mock_reset(SCENARIO_TIMEOUT_WHILE_RUNNING);
        g_mock.kill_pgroup_esrch = true;
        handle = 0;
        int32_t rc = invoke_ext(UINT64_C(50000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(g_mock.kill_calls == 2);
        assert(g_mock.kill_fallback_calls == 1);
        assert(g_mock.last_kill_pid == g_mock.fake_pid);
        assert(g_mock.last_kill_sig == SIGKILL);
        kova_rt_process_result_destroy(handle);
        assert(count_open_fds() == fds_before);
    }

    printf("POSIX_MOCK_HARNESS_OK\n");
    return 0;
}
"""

REAL_PROCESS_HARNESS_C = r"""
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
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kova_pal_debug_os.c"

int64_t keel_bytes_capacity(int64_t handle) { (void)handle; return 0; }
char* keel_bytes_data(int64_t handle) { (void)handle; return NULL; }
void keel_bytes_commit(int64_t handle, int64_t len) { (void)handle; (void)len; }
void keel_carrier_copy_stack_bounds(keel_machine_ctx_t* ctx) { (void)ctx; }
int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) {
    return fn ? fn(arg) : 0;
}
keel_io_err_t keel_reactor_close_fd(keel_reactor_t* reactor, intptr_t fd) {
    (void)reactor;
#if !defined(_WIN32)
    if (fd >= 0) close((int)fd);
#else
    (void)fd;
#endif
    return KEEL_IO_OK;
}
void keel_rt_set_args(int argc, char** argv) { (void)argc; (void)argv; }
keel_os_thread_id_t keel_os_thread_id(void) { return (keel_os_thread_id_t)0; }
static _Atomic int g_real_canceled = 0;

bool keel_cancel_is_canceled(const keel_cancel_state_t* cs) {
    return cs != NULL && atomic_load_explicit(&g_real_canceled, memory_order_acquire) != 0;
}

keel_cancel_subscription_t* keel_cancel_subscribe(keel_cancel_state_t* cs,
                                                  keel_cancel_notify_fn notify, void* arg) {
    if (!cs) return NULL;
    if (atomic_load_explicit(&g_real_canceled, memory_order_acquire) != 0) {
        if (notify) notify(arg);
        return NULL;
    }
    return (keel_cancel_subscription_t*)(uintptr_t)0x1;
}

void keel_cancel_unsubscribe(keel_cancel_subscription_t* subscription) {
    (void)subscription;
}

void* kova_offload_default_pool(void) { return NULL; }
int32_t kova_offload_arm_async(void* pool, void* callback, void* arg, void* cancel,
                               bool wait_admission, void* notify_cb, void* notify_ctx,
                               void** out_job) {
    (void)pool; (void)callback; (void)arg; (void)cancel;
    (void)wait_admission; (void)notify_cb; (void)notify_ctx;
    if (out_job) *out_job = NULL;
    return 10;
}
bool kova_offload_release_async_detached(void* job) { (void)job; return false; }
int64_t keel_sync_completion_create(void) { return 0; }
void keel_sync_completion_complete(int64_t completion) { (void)completion; }
void keel_sync_completion_destroy(int64_t completion) { (void)completion; }

uint64_t keel_monotonic_now_ns(void) {
#if defined(_WIN32)
    return GetTickCount64() * UINT64_C(1000000);
#else
    return kova_rt_proc_now_ns();
#endif
}

#if !defined(_WIN32)
static pid_t read_pid_file(const char* path) {
    FILE* f = fopen(path, "r");
    if (!f) return -1;
    long val = -1;
    int got = fscanf(f, "%ld", &val);
    fclose(f);
    return (got == 1 && val > 1) ? (pid_t)val : -1;
}

static bool pid_is_dead_or_zombie(pid_t pid) {
    if (kill(pid, 0) == -1 && errno == ESRCH) return true;
#if defined(__linux__)
    char path[64];
    snprintf(path, sizeof(path), "/proc/%d/status", (int)pid);
    FILE* f = fopen(path, "r");
    if (!f) return (kill(pid, 0) == -1 && errno == ESRCH);
    char line[256];
    bool zombie = false;
    while (fgets(line, sizeof(line), f)) {
        if (strncmp(line, "State:", 6) == 0) {
            const char* p = line + 6;
            while (*p == ' ' || *p == '\t') ++p;
            if (*p == 'Z' || *p == 'X') zombie = true;
            break;
        }
    }
    fclose(f);
    if (zombie) return true;
#endif
    return false;
}

static bool wait_pid_dead(pid_t pid) {
    for (int i = 0; i < 100; ++i) {
        if (pid_is_dead_or_zombie(pid)) return true;
        struct timespec ts = {0, 10000000};
        nanosleep(&ts, NULL);
    }
    return pid_is_dead_or_zombie(pid);
}

static void* pidfile_cancel_thread(void* arg) {
    const char* pidfile = (const char*)arg;
    for (int i = 0; i < 200; ++i) {
        if (read_pid_file(pidfile) > 1) break;
        struct timespec ts = {0, 10000000};
        nanosleep(&ts, NULL);
    }
    atomic_store_explicit(&g_real_canceled, 1, memory_order_release);
    return NULL;
}
#endif

uint32_t kova_debug_publish_image(const char* name, uint64_t base, uint64_t size, uint64_t slide,
                                  const char* build_id, uint32_t flags) {
    (void)name; (void)base; (void)size; (void)slide; (void)build_id; (void)flags;
    return 0;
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

#if defined(_WIN32)
static char* resolve_python_exe_utf8(int argc, char** argv) {
    DWORD needed = GetEnvironmentVariableW(L"KOVA_TEST_PYTHON_EXE", NULL, 0);
    if (needed > 0) {
        wchar_t* wide = (wchar_t*)malloc((size_t)needed * sizeof(wchar_t));
        assert(wide != NULL);
        DWORD written = GetEnvironmentVariableW(L"KOVA_TEST_PYTHON_EXE", wide, needed);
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
    assert(argc >= 2);
    size_t len = strlen(argv[1]) + 1;
    char* copy = (char*)malloc(len);
    assert(copy != NULL);
    memcpy(copy, argv[1], len);
    return copy;
}
#endif

int main(int argc, char** argv) {
#if defined(_WIN32)
    char* py_owned = resolve_python_exe_utf8(argc, argv);
    const char* py = py_owned;
#else
    assert(argc >= 2);
    const char* py = argv[1];
#endif
    uint8_t packed[4096];

    /* 1. Large stdin (>128 KiB) + concurrent stdout and stderr. */
    {
        const size_t payload_len = 196608; /* 192 KiB */
        uint8_t* payload = malloc(payload_len);
        assert(payload != NULL);
        for (size_t i = 0; i < payload_len; ++i) {
            payload[i] = (uint8_t)('a' + (i % 26));
        }
        const char* script =
            "import sys\n"
            "out = sys.stdout.buffer\n"
            "err = sys.stderr.buffer\n"
            "inp = sys.stdin.buffer\n"
            "while True:\n"
            "    chunk = inp.read(4096)\n"
            "    if not chunk:\n"
            "        break\n"
            "    out.write(chunk)\n"
            "    out.flush()\n"
            "    err.write(chunk[:512])\n"
            "    err.flush()\n";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            8u, payload, payload_len,
            524288, INT64_C(15000000000), &handle);
        free(payload);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_exit_code(handle) == 0);
        assert(kova_rt_process_result_timed_out(handle) == 0);
        assert(kova_rt_process_result_len(handle, 0) == (int64_t)payload_len);
        assert(kova_rt_process_result_len(handle, 1) > 0);
        kova_rt_process_result_destroy(handle);
    }

    /* 2. Timeout when child does not consume large stdin. */
    {
        const size_t payload_len = 131072;
        uint8_t* payload = malloc(payload_len);
        assert(payload != NULL);
        memset(payload, 'x', payload_len);
        const char* script = "import time; time.sleep(30)";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            8u, payload, payload_len,
            65536, INT64_C(300000000), &handle);
        /* Immediately poison/free payload after return to confirm no lingering writer reference. */
        memset(payload, 0xCC, payload_len);
        free(payload);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_timed_out(handle) == 1);
        kova_rt_process_result_destroy(handle);
    }

    /* 3. Child closes stdin early without reading large input. */
    {
        const size_t payload_len = 131072;
        uint8_t* payload = malloc(payload_len);
        assert(payload != NULL);
        memset(payload, 'z', payload_len);
        const char* script = "import sys; sys.stdin.close(); sys.stdout.write('early-closed')";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            8u, payload, payload_len,
            65536, INT64_C(10000000000), &handle);
        free(payload);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_exit_code(handle) == 0);
        assert(kova_rt_process_result_timed_out(handle) == 0);
        assert(kova_rt_process_result_len(handle, 0) == 12);
        kova_rt_process_result_destroy(handle);
    }

    /* 4. Empty stdin delivers EOF cleanly. */
    {
        const char* script = "import sys; data = sys.stdin.read(); sys.stdout.write('EOF:' + str(len(data)))";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            8u, NULL, 0,
            65536, INT64_C(10000000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_exit_code(handle) == 0);
        assert(kova_rt_process_result_timed_out(handle) == 0);
        assert(kova_rt_process_result_len(handle, 0) == 5);
        kova_rt_process_result_destroy(handle);
    }

    /* 5. Output exceeding max_bytes still completes cleanly with shared budget. */
    {
        const char* script =
            "import sys\n"
            "sys.stdout.write('O' * 40000)\n"
            "sys.stdout.flush()\n"
            "sys.stderr.write('E' * 40000)\n"
            "sys.stderr.flush()\n";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            0u, NULL, 0,
            1024, INT64_C(10000000000), &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_exit_code(handle) == 0);
        assert(kova_rt_process_result_timed_out(handle) == 0);
        assert(kova_rt_process_result_len(handle, 0) + kova_rt_process_result_len(handle, 1) == 1024);
        kova_rt_process_result_destroy(handle);
    }

    /* 6. Extreme timeout_ns (INT64_MAX) does not overflow timeout conversion or prematurely time out. */
    {
        const char* script = "import sys; sys.stdout.write('max-timeout-ok')";
        size_t plen = pack_argv3(packed, py, "-c", script);
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            0u, NULL, 0,
            65536, INT64_MAX, &handle);
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_exit_code(handle) == 0);
        assert(kova_rt_process_result_timed_out(handle) == 0);
        assert(kova_rt_process_result_len(handle, 0) == 14);
        kova_rt_process_result_destroy(handle);
    }

#if !defined(_WIN32)
    /* 7. sh -c 'sleep 60 &' with timeout kills background descendant and returns in finite time. */
    {
        const char* pidfile = "bg_timeout.pid";
        unlink(pidfile);
        uint64_t t0 = kova_rt_proc_now_ns();
        size_t plen = pack_argv3(packed, "sh", "-c", "sleep 60 & echo $! > bg_timeout.pid");
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            8u, NULL, 0,
            65536, INT64_C(200000000), &handle);
        uint64_t elapsed = kova_rt_proc_now_ns() - t0;
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_timed_out(handle) == 1);
        assert(elapsed < UINT64_C(5000000000));
        kova_rt_process_result_destroy(handle);
        pid_t bg_pid = read_pid_file(pidfile);
        assert(bg_pid > 1);
        assert(wait_pid_dead(bg_pid));
        unlink(pidfile);
    }

    /* 8. sh -c 'sleep 60 &' with cancellation kills background descendant and returns -4 in finite time. */
    {
        const char* pidfile = "bg_cancel.pid";
        unlink(pidfile);
        atomic_store_explicit(&g_real_canceled, 0, memory_order_release);
        pthread_t tid;
        assert(pthread_create(&tid, NULL, pidfile_cancel_thread, (void*)pidfile) == 0);
        uint64_t t0 = kova_rt_proc_now_ns();
        size_t plen = pack_argv3(packed, "sh", "-c", "sleep 60 & echo $! > bg_cancel.pid");
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext_impl(
            packed, plen, 3, "", NULL, 0, 0,
            8u, NULL, 0,
            65536, INT64_C(30000000000), (uintptr_t)1, NULL, 0, &handle);
        uint64_t elapsed = kova_rt_proc_now_ns() - t0;
        assert(pthread_join(tid, NULL) == 0);
        assert(rc == -4);
        assert(handle == 0);
        assert(elapsed < UINT64_C(5000000000));
        pid_t bg_pid = read_pid_file(pidfile);
        assert(bg_pid > 1);
        assert(wait_pid_dead(bg_pid));
        unlink(pidfile);
    }

    /* 9. sh -c 'sleep 60 & wait' with timeout kills entire process group and returns promptly. */
    {
        const char* pidfile = "bg_wait_timeout.pid";
        unlink(pidfile);
        uint64_t t0 = kova_rt_proc_now_ns();
        size_t plen = pack_argv3(packed, "sh", "-c", "sleep 60 & echo $! > bg_wait_timeout.pid; wait");
        int64_t handle = 0;
        int32_t rc = kova_rt_process_run_ext(
            packed, plen, 3, "", NULL, 0, 0,
            8u, NULL, 0,
            65536, INT64_C(200000000), &handle);
        uint64_t elapsed = kova_rt_proc_now_ns() - t0;
        assert(rc == 0);
        assert(handle != 0);
        assert(kova_rt_process_result_timed_out(handle) == 1);
        assert(elapsed < UINT64_C(5000000000));
        kova_rt_process_result_destroy(handle);
        pid_t bg_pid = read_pid_file(pidfile);
        assert(bg_pid > 1);
        assert(wait_pid_dead(bg_pid));
        unlink(pidfile);
    }
#endif

#if defined(_WIN32)
    free(py_owned);
#endif
    printf("REAL_PROCESS_HARNESS_OK\n");
    return 0;
}
"""


def _find_c_compiler() -> str | None:
    if os.environ.get("CC"):
        return os.environ["CC"]
    candidates = ("cc", "clang", "gcc") if os.name != "nt" else ("clang", "gcc", "cl", "clang-cl")
    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return found
    return None


def _build_real_process_compile_cmd(
    cc: str,
    src: Path,
    exe: Path,
    obj: Path,
    *,
    is_windows: bool | None = None,
    platform: str | None = None,
) -> list[str]:
    win = (os.name == "nt") if is_windows is None else is_windows
    plat = sys.platform if platform is None else platform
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
        if plat.startswith("linux"):
            cmd.append("-ldl")
    return cmd


class R36ProcessExtTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="r36-proc-ext-", dir="/tmp" if os.name != "nt" else None)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_pal_debug_os_balanced_preprocessor_guards(self) -> None:
        text = PAL_OS_C.read_text(encoding="utf-8")
        _check_balanced_ifdefs(text, str(PAL_OS_C))
        self.assertIn("kova_rt_posix_child_owned", text)
        self.assertIn("kova_rt_win_stdin_writer_proc", text)
        self.assertIn("kova_rt_win_stdin_stop_and_join", text)
        self.assertIn("win_cmd_deadline_ns", text)
        self.assertIn("waitid(P_PID", text)
        self.assertIn("kova_rt_process_ext_job_create", text)
        self.assertIn("POSIX_SPAWN_SETPGROUP", text)
        self.assertIn("kova_posix_kill_process_tree", text)
        self.assertIn("kill(-pid, sig)", text)
        self.assertIn("ESRCH", text)

    def test_windows_compiler_command_contract(self) -> None:
        src = self.root / "real_process_harness.c"
        exe = self.root / "real_process_harness.exe"
        obj = self.root / "real_process_harness.obj"

        cl_cmd = _build_real_process_compile_cmd(
            r"C:\Program Files\MSVC\cl.exe", src, exe, obj, is_windows=True, platform="win32"
        )
        self.assertIn("/std:c11", cl_cmd)
        self.assertIn("/experimental:c11atomics", cl_cmd)
        self.assertIn("/utf-8", cl_cmd)
        self.assertIn("/D_CRT_SECURE_NO_WARNINGS", cl_cmd)
        self.assertIn(f"/Fo:{obj}", cl_cmd)
        self.assertIn(f"/Fe:{exe}", cl_cmd)

        clang_cl_cmd = _build_real_process_compile_cmd(
            "clang-cl", src, exe, obj, is_windows=True, platform="win32"
        )
        self.assertIn("/clang:-std=c11", clang_cl_cmd)
        self.assertNotIn("/experimental:c11atomics", clang_cl_cmd)
        self.assertIn("/D_CRT_SECURE_NO_WARNINGS", clang_cl_cmd)
        self.assertIn(f"/Fo:{obj}", clang_cl_cmd)

        win_clang_cmd = _build_real_process_compile_cmd(
            "clang.exe", src, exe, obj, is_windows=True, platform="win32"
        )
        self.assertIn("-std=c11", win_clang_cmd)
        self.assertIn("-DWIN32_LEAN_AND_MEAN", win_clang_cmd)
        self.assertIn("-DNOMINMAX", win_clang_cmd)
        self.assertIn("-D_CRT_SECURE_NO_WARNINGS", win_clang_cmd)
        self.assertIn("-lws2_32", win_clang_cmd)
        self.assertIn("-lpsapi", win_clang_cmd)

    def test_posix_lifecycle_and_error_cleanup_with_mocked_syscalls(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX syscall mock harness runs on Linux/macOS")
        cc = _find_c_compiler()
        if not cc:
            self.skipTest("No C compiler found on host")

        src = self.root / "posix_mock_harness.c"
        exe = self.root / "posix_mock_harness"
        src.write_text(POSIX_MOCK_HARNESS_C, encoding="utf-8")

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
            "-lpthread",
        ]
        if sys.platform.startswith("linux"):
            cmd.append("-ldl")

        subprocess.run(cmd, cwd=self.root, check=True, capture_output=True, text=True, timeout=30)
        proc = subprocess.run([str(exe)], cwd=self.root, check=True, capture_output=True, text=True, timeout=15)
        self.assertIn("POSIX_MOCK_HARNESS_OK", proc.stdout)

    def test_real_process_ext_concurrent_io_and_edge_cases(self) -> None:
        cc = _find_c_compiler()
        if not cc:
            self.skipTest("No C compiler found on host")

        src = self.root / "real_process_harness.c"
        exe = self.root / ("real_process_harness.exe" if os.name == "nt" else "real_process_harness")
        obj = self.root / "real_process_harness.obj"
        src.write_text(REAL_PROCESS_HARNESS_C, encoding="utf-8")

        cmd = _build_real_process_compile_cmd(cc, src, exe, obj)
        subprocess.run(cmd, cwd=self.root, check=True, capture_output=True, text=True, timeout=30)
        env = dict(os.environ)
        env["KOVA_TEST_PYTHON_EXE"] = sys.executable
        proc = subprocess.run(
            [str(exe), sys.executable],
            cwd=self.root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertIn("REAL_PROCESS_HARNESS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
