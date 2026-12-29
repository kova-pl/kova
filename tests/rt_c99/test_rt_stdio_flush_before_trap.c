#if !defined(_WIN32)
#if defined(__APPLE__)
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE 1
#endif
#elif !defined(_XOPEN_SOURCE)
#define _XOPEN_SOURCE 700
#endif
#endif

#if defined(__clang__) && __STDC_VERSION__ < 201112L
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__) && __STDC_VERSION__ < 201112L
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "kova/runtime/rt_internal.h"
#if defined(__clang__) && __STDC_VERSION__ < 201112L
#pragma clang diagnostic pop
#elif defined(__GNUC__) && __STDC_VERSION__ < 201112L
#pragma GCC diagnostic pop
#endif

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern void keel_println(const char* s);
extern void keel_print_str(const char* s);
extern void keel_print_i64(int64_t v);
extern void keel_trap(const char* msg);
extern void keel_assert_eq(int64_t a, int64_t b);

#if !defined(_WIN32)
#include <errno.h>
#include <sys/wait.h>
#include <unistd.h>

static void require(bool cond, const char* msg) {
    if (!cond) {
        fprintf(stderr, "FAIL: %s\n", msg);
        exit(1);
    }
}

static size_t read_all(int fd, char* buf, size_t cap) {
    size_t total = 0;
    while (total + 1 < cap) {
        ssize_t n = read(fd, buf + total, cap - 1 - total);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        total += (size_t)n;
    }
    buf[total] = '\0';
    return total;
}

typedef void (*child_fn)(void);

static int run_child_separate_pipes(child_fn fn, char* out_buf, size_t out_cap,
                                    char* err_buf, size_t err_cap) {
    int out_pipe[2];
    int err_pipe[2];
    require(pipe(out_pipe) == 0, "pipe(out) failed");
    require(pipe(err_pipe) == 0, "pipe(err) failed");
    fflush(NULL);

    pid_t pid = fork();
    require(pid >= 0, "fork failed");
    if (pid == 0) {
        close(out_pipe[0]);
        close(err_pipe[0]);
        if (dup2(out_pipe[1], STDOUT_FILENO) < 0) _Exit(125);
        if (dup2(err_pipe[1], STDERR_FILENO) < 0) _Exit(125);
        close(out_pipe[1]);
        close(err_pipe[1]);
        fn();
        _Exit(0);
    }

    close(out_pipe[1]);
    close(err_pipe[1]);
    read_all(out_pipe[0], out_buf, out_cap);
    read_all(err_pipe[0], err_buf, err_cap);
    close(out_pipe[0]);
    close(err_pipe[0]);

    int status = 0;
    require(waitpid(pid, &status, 0) == pid, "waitpid failed");
    require(WIFEXITED(status), "child did not exit normally");
    return WEXITSTATUS(status);
}

static int run_child_merged_pipe(child_fn fn, char* merged_buf, size_t merged_cap) {
    int merged_pipe[2];
    require(pipe(merged_pipe) == 0, "pipe(merged) failed");
    fflush(NULL);

    pid_t pid = fork();
    require(pid >= 0, "fork failed");
    if (pid == 0) {
        close(merged_pipe[0]);
        if (dup2(merged_pipe[1], STDOUT_FILENO) < 0) _Exit(125);
        if (dup2(merged_pipe[1], STDERR_FILENO) < 0) _Exit(125);
        close(merged_pipe[1]);
        fn();
        _Exit(0);
    }

    close(merged_pipe[1]);
    read_all(merged_pipe[0], merged_buf, merged_cap);
    close(merged_pipe[0]);

    int status = 0;
    require(waitpid(pid, &status, 0) == pid, "waitpid failed");
    require(WIFEXITED(status), "child did not exit normally");
    return WEXITSTATUS(status);
}

static void child_print_then_trap(void) {
    keel_rt_domain_boot();
    keel_println("[PASS] step 1");
    keel_print_i64(42);
    keel_print_str("before trap");
    keel_trap("boom");
}

static void child_ordered_trap(void) {
    keel_rt_domain_boot();
    keel_println("ordered stdout line");
    keel_print_str("trailing-no-nl");
    keel_trap("ordered trap");
}

static void child_fatal_trap(void) {
    keel_rt_domain_boot();
    keel_print_str("before fatal_trap");
    keel_rt_fatal_trap("direct fatal");
}

static int64_t inner_trap_for_rethrow(void* arg) {
    (void)arg;
    keel_trap("rethrow boom");
    return 0;
}

static void child_rethrow_trap(void) {
    keel_rt_domain_boot();
    int64_t result = 0;
    keel_trap_info_t info;
    memset(&info, 0, sizeof(info));
    bool ok = keel_rt_isolate_call(inner_trap_for_rethrow, NULL, NULL, NULL, &result, &info);
    if (ok) _Exit(124);
    keel_println("[PASS] caught before rethrow");
    keel_print_str("before rethrow");
    keel_trap_rethrow(&info);
}

static void child_rethrow_null(void) {
    keel_rt_domain_boot();
    keel_print_str("before null rethrow");
    keel_trap_rethrow(NULL);
}

static void child_assert_eq_fail(void) {
    keel_rt_domain_boot();
    keel_println("[PASS] pre-assert");
    keel_print_str("before assert");
    keel_assert_eq(1, 2);
}

static int64_t inner_isolated_trap(void* arg) {
    (void)arg;
    keel_println("inside isolated");
    keel_trap("isolated boom");
    return 0;
}

static void child_isolated_recovery(void) {
    keel_rt_domain_boot();
    int64_t result = 0;
    keel_trap_info_t info;
    memset(&info, 0, sizeof(info));
    bool ok = keel_rt_isolate_call(inner_isolated_trap, NULL, NULL, NULL, &result, &info);
    if (ok) _Exit(124);
    keel_println("recovered ok");
    fflush(NULL);
}

static void test_trap_flushes_stdout_in_pipe(void) {
    char out[4096];
    char err[4096];
    int code = run_child_separate_pipes(child_print_then_trap, out, sizeof(out), err, sizeof(err));
    require(code == 101, "keel_trap should exit with 101");
    require(strcmp(out, "[PASS] step 1\n42\nbefore trap") == 0,
            "stdout before keel_trap must be fully flushed in pipe mode");
    require(strstr(err, "keel runtime trap: boom\n") != NULL,
            "stderr must contain trap diagnostic");
}

static void test_trap_preserves_stdout_before_stderr_order(void) {
    char merged[4096];
    int code = run_child_merged_pipe(child_ordered_trap, merged, sizeof(merged));
    require(code == 101, "ordered keel_trap should exit with 101");
    const char* out_pos = strstr(merged, "ordered stdout line\ntrailing-no-nl");
    const char* err_pos = strstr(merged, "keel runtime trap: ordered trap\n");
    require(out_pos != NULL, "merged pipe must contain full stdout");
    require(err_pos != NULL, "merged pipe must contain trap stderr");
    require(out_pos < err_pos, "stdout must appear before trap stderr in merged pipe");
}

static void test_direct_fatal_trap_flushes_stdout(void) {
    char out[4096];
    char err[4096];
    int code = run_child_separate_pipes(child_fatal_trap, out, sizeof(out), err, sizeof(err));
    require(code == 101, "keel_rt_fatal_trap should exit with 101");
    require(strcmp(out, "before fatal_trap") == 0,
            "stdout before keel_rt_fatal_trap must be flushed");
    require(strstr(err, "keel runtime trap: direct fatal\n") != NULL,
            "stderr must contain direct fatal message");
}

static void test_rethrow_flushes_stdout(void) {
    char out[4096];
    char err[4096];
    int code = run_child_separate_pipes(child_rethrow_trap, out, sizeof(out), err, sizeof(err));
    require(code == 101, "keel_trap_rethrow should exit with 101");
    require(strcmp(out, "[PASS] caught before rethrow\nbefore rethrow") == 0,
            "stdout before keel_trap_rethrow must be flushed");
    require(strstr(err, "keel runtime trap: rethrow boom\n") != NULL,
            "stderr must contain rethrown trap message");

    code = run_child_separate_pipes(child_rethrow_null, out, sizeof(out), err, sizeof(err));
    require(code == 101, "keel_trap_rethrow(NULL) should exit with 101");
    require(strcmp(out, "before null rethrow") == 0,
            "stdout before keel_trap_rethrow(NULL) must be flushed");
    require(strstr(err, "keel runtime trap: missing trap info for rethrow\n") != NULL,
            "stderr must contain null rethrow diagnostic");
}

static void test_assert_eq_flushes_stdout_before_stderr(void) {
    char merged[4096];
    int code = run_child_merged_pipe(child_assert_eq_fail, merged, sizeof(merged));
    require(code == 101, "uncaught keel_assert_eq panic should exit with 101");
    const char* out_pos = strstr(merged, "[PASS] pre-assert\nbefore assert");
    const char* err_pos = strstr(merged, "assertion failed: 1 != 2\n");
    require(out_pos != NULL, "merged pipe must contain stdout before assert failure");
    require(err_pos != NULL, "merged pipe must contain assertion failure stderr");
    require(out_pos < err_pos, "stdout must appear before assertion stderr in merged pipe");
}

static void test_isolated_trap_recovers_without_fatal_stderr(void) {
    char out[4096];
    char err[4096];
    int code = run_child_separate_pipes(child_isolated_recovery, out, sizeof(out), err, sizeof(err));
    require(code == 0, "isolated trap should recover and exit 0");
    require(strcmp(out, "inside isolated\nrecovered ok\n") == 0,
            "stdout across isolated recovery must be preserved");
    require(err[0] == '\0', "isolated trap recovery must not emit fatal stderr");
}
#endif

int main(void) {
#if !defined(_WIN32)
    test_trap_flushes_stdout_in_pipe();
    test_trap_preserves_stdout_before_stderr_order();
    test_direct_fatal_trap_flushes_stdout();
    test_rethrow_flushes_stdout();
    test_assert_eq_flushes_stdout_before_stderr();
    test_isolated_trap_recovers_without_fatal_stderr();
#endif
    return 0;
}
