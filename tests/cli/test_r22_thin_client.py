"""R22-02 regression tests for kova_thin_client.c:
- JSON container depth budget (root object = depth 1, max 64)
- Bounded numeric slice parsing, full int64_t range, and RFC 8259 number lexing
- Output OOM error propagation across stop / status running / status stopped
- Exact watch option routing (--watch-once, --watch-cycles=N, --watch-cycles N, -- delimiter)
- Normal daemon exec, ping, status, and stop responses
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
THIN_SRC = ROOT / "runtime" / "native" / "kova_thin_client.c"


def _find_c_compiler() -> str:
    env_cc = os.environ.get("CC", "")
    if env_cc and shutil.which(env_cc):
        return env_cc
    for cand in ("clang", "cc", "gcc"):
        found = shutil.which(cand)
        if found:
            return found
    raise RuntimeError("No C compiler found (tried $CC, clang, cc, gcc)")


def _compile_c(src: Path, out_bin: Path, extra_flags: list[str] | None = None) -> None:
    cc = _find_c_compiler()
    cmd = [cc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror"]
    ver = subprocess.run([cc, "--version"], capture_output=True, text=True).stdout.lower()
    if "gcc" in ver and "clang" not in ver:
        cmd.append("-Wno-format-truncation")
    if extra_flags:
        cmd.extend(extra_flags)
    cmd.extend([str(src), "-o", str(out_bin)])
    if os.name == "nt":
        cmd.append("-lws2_32")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"Compile failed ({' '.join(cmd)}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF on daemon socket")
        buf.extend(chunk)
    return bytes(buf)


def _recv_frame(conn: socket.socket) -> dict:
    hdr = _recv_exact(conn, 4)
    (length,) = struct.unpack("<I", hdr)
    payload = _recv_exact(conn, length)
    return json.loads(payload.decode("utf-8"))


def _send_frame(conn: socket.socket, payload: bytes) -> None:
    conn.sendall(struct.pack("<I", len(payload)) + payload)


class _MockDaemonServer:
    """Minimal AF_UNIX framed JSON mock daemon matching daemon_protocol v1."""

    def __init__(self, sock_path: Path, handler) -> None:
        self.sock_path = sock_path
        self.handler = handler
        self.requests: list[dict] = []
        self._stop_evt = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(sock_path))
        self._sock.listen(16)
        self._sock.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop_evt.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                try:
                    req = _recv_frame(conn)
                except Exception:
                    continue
                self.requests.append(req)
                raw_resp, remove_sock = self.handler(req)
                if raw_resp is not None:
                    if isinstance(raw_resp, str):
                        raw_resp = raw_resp.encode("utf-8")
                    _send_frame(conn, raw_resp)
                if remove_sock:
                    self._stop_evt.set()
                    try:
                        self.sock_path.unlink()
                    except OSError:
                        pass
                    break

    def close(self) -> None:
        self._stop_evt.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        try:
            if self.sock_path.exists():
                self.sock_path.unlink()
        except OSError:
            pass


_C_HARNESS_SOURCE = r"""
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if !defined(_WIN32)
#include <sys/mman.h>
#include <unistd.h>
#endif

static int g_realloc_fail_countdown = -1;
static int g_realloc_count = 0;

static void *test_realloc(void *ptr, size_t size) {
    g_realloc_count++;
    if (g_realloc_fail_countdown == 0) {
        errno = ENOMEM;
        return NULL;
    }
    if (g_realloc_fail_countdown > 0) {
        g_realloc_fail_countdown--;
    }
    return realloc(ptr, size);
}

#define realloc test_realloc
#define main kova_thin_main_under_test
#include "kova_thin_client.c"
#undef main
#undef realloc

static void reset_oom(void) {
    g_realloc_fail_countdown = -1;
    g_realloc_count = 0;
}

static void free_exec_resp(DaemonExecResp *r) {
    buf_free(&r->error);
    buf_free(&r->out);
    buf_free(&r->err);
}

static char *make_nested_arrays_json(size_t inner_levels, const char *leaf, bool include_exit) {
    size_t cap = inner_levels * 2 + 128;
    char *buf = (char *)malloc(cap);
    assert(buf != NULL);
    size_t pos = 0;
    if (include_exit) {
        pos += (size_t)snprintf(buf + pos, cap - pos, "{\"ok\":true,\"exit_code\":7,\"x\":");
    } else {
        pos += (size_t)snprintf(buf + pos, cap - pos, "{\"ok\":true,\"x\":");
    }
    for (size_t i = 0; i < inner_levels; ++i) buf[pos++] = '[';
    if (leaf && *leaf) {
        size_t llen = strlen(leaf);
        memcpy(buf + pos, leaf, llen);
        pos += llen;
    }
    for (size_t i = 0; i < inner_levels; ++i) buf[pos++] = ']';
    buf[pos++] = '}';
    buf[pos] = '\0';
    return buf;
}

static char *make_nested_objects_json(size_t inner_levels, const char *leaf, bool include_exit) {
    size_t cap = inner_levels * 8 + 128;
    char *buf = (char *)malloc(cap);
    assert(buf != NULL);
    size_t pos = 0;
    if (include_exit) {
        pos += (size_t)snprintf(buf + pos, cap - pos, "{\"ok\":true,\"exit_code\":3,\"x\":");
    } else {
        pos += (size_t)snprintf(buf + pos, cap - pos, "{\"ok\":true,\"x\":");
    }
    for (size_t i = 0; i < inner_levels; ++i) {
        if (i + 1 == inner_levels && (!leaf || !*leaf)) {
            memcpy(buf + pos, "{", 1);
            pos += 1;
        } else {
            memcpy(buf + pos, "{\"a\":", 5);
            pos += 5;
        }
    }
    if (leaf && *leaf) {
        size_t llen = strlen(leaf);
        memcpy(buf + pos, leaf, llen);
        pos += llen;
    }
    for (size_t i = 0; i < inner_levels; ++i) buf[pos++] = '}';
    buf[pos++] = '}';
    buf[pos] = '\0';
    return buf;
}

static void test_depth_budget(void) {
    /* Root object counts as depth 1 -> 63 inner containers = total depth 64 (allowed). */
    const size_t max_inner = KOVA_JSON_MAX_DEPTH - 1;
    const size_t over_inner = KOVA_JSON_MAX_DEPTH;

    const char *leaves[2] = { "", "42" };
    for (int li = 0; li < 2; ++li) {
        char *ok_arr = make_nested_arrays_json(max_inner, leaves[li], true);
        DaemonExecResp er;
        assert(parse_exec_response(ok_arr, strlen(ok_arr), &er));
        assert(er.ok && er.exit_code == 7);
        free_exec_resp(&er);
        bool ok_val = false;
        assert(parse_ok_response(ok_arr, strlen(ok_arr), &ok_val));
        assert(ok_val);
        free(ok_arr);

        char *bad_arr = make_nested_arrays_json(over_inner, leaves[li], true);
        assert(!parse_exec_response(bad_arr, strlen(bad_arr), &er));
        free_exec_resp(&er);
        ok_val = false;
        assert(!parse_ok_response(bad_arr, strlen(bad_arr), &ok_val));
        free(bad_arr);

        char *ok_obj = make_nested_objects_json(max_inner, leaves[li], true);
        assert(parse_exec_response(ok_obj, strlen(ok_obj), &er));
        assert(er.ok && er.exit_code == 3);
        free_exec_resp(&er);
        ok_val = false;
        assert(parse_ok_response(ok_obj, strlen(ok_obj), &ok_val));
        assert(ok_val);
        free(ok_obj);

        char *bad_obj = make_nested_objects_json(over_inner, leaves[li], true);
        assert(!parse_exec_response(bad_obj, strlen(bad_obj), &er));
        free_exec_resp(&er);
        ok_val = false;
        assert(!parse_ok_response(bad_obj, strlen(bad_obj), &ok_val));
        free(bad_obj);
    }
}

static void test_numeric_slices(void) {
    /* Non-NUL-terminated slices with trailing digits right after end. */
    const char *raw1 = "123456";
    JsonCur c1 = { raw1, raw1 + 3 };
    int64_t v = 0;
    assert(json_parse_i64(&c1, &v));
    assert(v == 123);
    assert(c1.p == c1.end);

    const char *raw2 = "-987654";
    JsonCur c2 = { raw2, raw2 + 4 };
    assert(json_parse_i64(&c2, &v));
    assert(v == -987);
    assert(c2.p == c2.end);

    const char *raw3 = "12.34e+567";
    JsonCur c3 = { raw3, raw3 + 5 }; /* "12.34" */
    assert(json_skip_number(&c3));
    assert(c3.p == c3.end);

    /* Guard-page test on POSIX: any read past c.end triggers SIGSEGV. */
#if !defined(_WIN32)
    long page_sz = sysconf(_SC_PAGESIZE);
    assert(page_sz > 0);
    char *region = (char *)mmap(NULL, (size_t)page_sz * 2, PROT_READ | PROT_WRITE,
                                MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(region != MAP_FAILED);
    assert(mprotect(region + page_sz, (size_t)page_sz, PROT_NONE) == 0);

    const char *exact_num = "9223372036854775807";
    size_t nlen = strlen(exact_num);
    char *tail = region + page_sz - nlen;
    memcpy(tail, exact_num, nlen);
    JsonCur gc = { tail, tail + nlen };
    v = 0;
    assert(json_parse_i64(&gc, &v));
    assert(v == INT64_MAX);
    assert(gc.p == gc.end);

    const char *exact_flt = "-123.45e-6";
    size_t flen = strlen(exact_flt);
    char *ftail = region + page_sz - flen;
    memcpy(ftail, exact_flt, flen);
    JsonCur fc = { ftail, ftail + flen };
    assert(json_skip_number(&fc));
    assert(fc.p == fc.end);

    const char *exact_json = "{\"ok\":true,\"exit_code\":42,\"n\":1.25e+3}";
    size_t jlen = strlen(exact_json);
    char *jtail = region + page_sz - jlen;
    memcpy(jtail, exact_json, jlen);
    DaemonExecResp er;
    assert(parse_exec_response(jtail, jlen, &er));
    assert(er.ok && er.exit_code == 42);
    free_exec_resp(&er);
    bool ok_val = false;
    assert(parse_ok_response(jtail, jlen, &ok_val));
    assert(ok_val);

    munmap(region, (size_t)page_sz * 2);
#endif
}

static void test_int64_range(void) {
    struct {
        const char *text;
        bool valid;
        int64_t expected;
    } cases[] = {
        { "0", true, 0 },
        { "-0", true, 0 },
        { "1", true, 1 },
        { "-1", true, -1 },
        { "9223372036854775807", true, INT64_MAX },
        { "-9223372036854775808", true, INT64_MIN },
        { "9223372036854775808", false, 0 },
        { "-9223372036854775809", false, 0 },
        { "9999999999999999999999999", false, 0 },
        { "-9999999999999999999999999", false, 0 },
        { "+1", false, 0 },
        { "01", false, 0 },
        { "-01", false, 0 },
        { "00", false, 0 },
        { "1.0", false, 0 },
        { "1e2", false, 0 },
        { "-", false, 0 },
        { "", false, 0 },
    };
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i) {
        JsonCur c = { cases[i].text, cases[i].text + strlen(cases[i].text) };
        int64_t out = 0;
        bool ok = json_parse_i64(&c, &out);
        assert(ok == cases[i].valid);
        if (ok) {
            assert(out == cases[i].expected);
            assert(c.p == c.end);
        }
    }

    /* Full response check for INT64_MAX, INT64_MIN, and overflow. */
    DaemonExecResp er;
    const char *jmax = "{\"ok\":true,\"exit_code\":9223372036854775807}";
    assert(parse_exec_response(jmax, strlen(jmax), &er));
    assert(er.ok && er.exit_code == INT64_MAX);
    free_exec_resp(&er);

    const char *jmin = "{\"ok\":true,\"exit_code\":-9223372036854775808}";
    assert(parse_exec_response(jmin, strlen(jmin), &er));
    assert(er.ok && er.exit_code == INT64_MIN);
    free_exec_resp(&er);

    const char *jover = "{\"ok\":true,\"exit_code\":9223372036854775808}";
    assert(!parse_exec_response(jover, strlen(jover), &er));
    free_exec_resp(&er);

    const char *junder = "{\"ok\":true,\"exit_code\":-9223372036854775809}";
    assert(!parse_exec_response(junder, strlen(junder), &er));
    free_exec_resp(&er);
}

static void test_json_lexing(void) {
    const char *valid_nums[] = {
        "0", "-0", "42", "-42", "0.0", "0.123456", "-3.14159",
        "1e0", "1E0", "1e+10", "1E-10", "-123.456e+78", "0.0E-0"
    };
    for (size_t i = 0; i < sizeof(valid_nums) / sizeof(valid_nums[0]); ++i) {
        char buf[256];
        snprintf(buf, sizeof(buf), " \t\r\n{\"ok\": true,\n\t\"exit_code\": 0,\r\n\"num\": %s }\n", valid_nums[i]);
        DaemonExecResp er;
        assert(parse_exec_response(buf, strlen(buf), &er));
        assert(er.ok && er.exit_code == 0);
        free_exec_resp(&er);
        bool ok_val = false;
        assert(parse_ok_response(buf, strlen(buf), &ok_val));
        assert(ok_val);
    }

    /* Long number skipped with zero heap allocations. */
    size_t long_digits = 20000;
    size_t lcap = long_digits + 64;
    char *ljson = (char *)malloc(lcap);
    assert(ljson != NULL);
    size_t pos = (size_t)snprintf(ljson, lcap, "{\"ok\":true,\"big\":1");
    memset(ljson + pos, '9', long_digits);
    pos += long_digits;
    pos += (size_t)snprintf(ljson + pos, lcap - pos, ".5e+123}");
    reset_oom();
    /* Verify json_skip_number itself makes 0 realloc calls. */
    JsonCur lc = { ljson + 18, ljson + pos - 1 };
    assert(json_skip_number(&lc));
    assert(lc.p == lc.end);
    assert(g_realloc_count == 0);
    bool ok_val = false;
    assert(parse_ok_response(ljson, pos, &ok_val));
    assert(ok_val);
    free(ljson);

    /* Non-JSON numeric forms must be rejected in both parsers. */
    const char *invalid_nums[] = {
        "+1", "+0", "01", "-01", "00", ".5", "-.5", "1.", "-1.",
        "1e", "1E", "1e+", "1e-", "1.2e+", "NaN", "nan", "Infinity",
        "-Infinity", "inf", "0x10", "0x1p2", "\v1", "\f1"
    };
    for (size_t i = 0; i < sizeof(invalid_nums) / sizeof(invalid_nums[0]); ++i) {
        char buf[256];
        snprintf(buf, sizeof(buf), "{\"ok\":true,\"x\":%s}", invalid_nums[i]);
        DaemonExecResp er;
        assert(!parse_exec_response(buf, strlen(buf), &er));
        free_exec_resp(&er);
        bool ok_v = false;
        assert(!parse_ok_response(buf, strlen(buf), &ok_v));
    }

    /* Trailing garbage rejected in both parsers. */
    const char *trailing = "{\"ok\":true}trailing";
    DaemonExecResp er;
    assert(!parse_exec_response(trailing, strlen(trailing), &er));
    free_exec_resp(&er);
    bool ok_v = false;
    assert(!parse_ok_response(trailing, strlen(trailing), &ok_v));
}

static void test_watch_routing_unit(void) {
    struct {
        int argc;
        char *argv[10];
        bool expect_fallback;
        int expect_d_argc;
    } cases[] = {
        /* Unbounded --watch -> fallback */
        { 4, { "kova", "check", "a.kova", "--watch", NULL }, true, 4 },
        /* Valid bounded watch options -> daemon */
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-once", NULL }, false, 5 },
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-cycles=3", NULL }, false, 5 },
        { 6, { "kova", "check", "a.kova", "--watch", "--watch-cycles", "3", NULL }, false, 6 },
        /* Near-misspellings and missing value -> fallback */
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-cycl", NULL }, true, 5 },
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-cyclesfoo", NULL }, true, 5 },
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-cycles-extra", NULL }, true, 5 },
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-cycles=", NULL }, true, 5 },
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-cycles", NULL }, true, 5 },
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-once=1", NULL }, true, 5 },
        { 5, { "kova", "check", "a.kova", "--watch", "--watch-once2", NULL }, true, 5 },
        /* Delimiter `--` isolation */
        { 5, { "kova", "run", "a.kova", "--", "--watch", NULL }, false, 5 },
        { 6, { "kova", "check", "a.kova", "--watch", "--", "--watch-once", NULL }, true, 6 },
        { 6, { "kova", "check", "a.kova", "--watch", "--", "--watch-cycles=2", NULL }, true, 6 },
        { 7, { "kova", "check", "a.kova", "--watch", "--", "--watch-cycles", "2", NULL }, true, 7 },
        { 7, { "kova", "check", "a.kova", "--watch", "--watch-cycles", "--", "--watch-once", NULL }, true, 7 },
    };

    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i) {
        char *d_argv[12];
        char *f_argv[12];
        int d_argc = 0, f_argc = 0;
        ThinClientRouteFlags flags;
        collect_client_route_args(cases[i].argc, cases[i].argv, d_argv, &d_argc, f_argv, &f_argc, &flags);
        bool will_fallback = flags.has_no_daemon || (flags.has_watch && !flags.has_watch_bounded) || flags.has_stdin;
        assert(will_fallback == cases[i].expect_fallback);
        assert(d_argc == cases[i].expect_d_argc);
        assert(f_argc == cases[i].expect_d_argc);
    }
}

#if !defined(_WIN32)
static void run_oom_branch(const char *core_bin, int argc, char **argv, int fail_at) {
    int pipefd[2];
    assert(pipe(pipefd) == 0);
    int saved_stdout = dup(STDOUT_FILENO);
    assert(saved_stdout >= 0);
    assert(dup2(pipefd[1], STDOUT_FILENO) >= 0);
    close(pipefd[1]);

    g_realloc_count = 0;
    g_realloc_fail_countdown = fail_at;
    int rc = handle_daemon_status_or_stop(core_bin, argc, argv);
    reset_oom();

    fflush(stdout);
    assert(dup2(saved_stdout, STDOUT_FILENO) >= 0);
    close(saved_stdout);

    char out_buf[256];
    ssize_t n = read(pipefd[0], out_buf, sizeof(out_buf));
    close(pipefd[0]);
    assert(rc != 0);
    assert(n == 0);
}

static void test_oom_branches(const char *core_bin, const char *running_sock, const char *stopped_sock) {
    /* 1. daemon stop (text & json) on stopped socket: output buffer allocation is the 1st realloc. */
    char *stop_text[] = { "kova", "daemon", "stop", "--socket", (char *)(uintptr_t)stopped_sock, NULL };
    run_oom_branch(core_bin, 5, stop_text, 0);
    char *stop_json[] = { "kova", "daemon", "stop", "--socket", (char *)(uintptr_t)stopped_sock, "--json", NULL };
    run_oom_branch(core_bin, 6, stop_json, 0);

    /* 2. daemon status stopped (text & json): output buffer allocation is the 1st realloc. */
    char *st_stop_text[] = { "kova", "daemon", "status", "--socket", (char *)(uintptr_t)stopped_sock, NULL };
    run_oom_branch(core_bin, 5, st_stop_text, 0);
    char *st_stop_json[] = { "kova", "daemon", "status", "--socket", (char *)(uintptr_t)stopped_sock, "--json", NULL };
    run_oom_branch(core_bin, 6, st_stop_json, 0);

    /* 3. daemon status running (text & json):
     *    realloc #0 is uds_recv_frame(&resp); realloc #1 is output buffer construction! */
    char *st_run_text[] = { "kova", "daemon", "status", "--socket", (char *)(uintptr_t)running_sock, NULL };
    run_oom_branch(core_bin, 5, st_run_text, 1);
    char *st_run_json[] = { "kova", "daemon", "status", "--socket", (char *)(uintptr_t)running_sock, "--json", NULL };
    run_oom_branch(core_bin, 6, st_run_json, 1);
}
#endif

int main(int argc, char **argv) {
    test_depth_budget();
    test_numeric_slices();
    test_int64_range();
    test_json_lexing();
    test_watch_routing_unit();
#if !defined(_WIN32)
    if (argc >= 4 && strcmp(argv[1], "--oom") == 0) {
        test_oom_branches(argv[2], argv[3], argv[4]);
    } else if (argc >= 5 && strcmp(argv[1], "--path-bounds") == 0) {
        /* argv[2]: truncated-prefix dir (with decoy executable), argv[3]: valid dir, argv[4]: target name */
        const char *trunc_dir = argv[2];
        const char *valid_dir = argv[3];
        const char *target_name = argv[4];
        size_t over_len = (size_t)PATH_MAX + 64;
        char *over_entry = (char *)malloc(over_len + 1);
        assert(over_entry != NULL);
        memset(over_entry, 'z', over_len);
        over_entry[0] = '/';
        over_entry[over_len] = '\0';

        size_t path_cap = over_len + strlen(trunc_dir) + strlen(valid_dir) + 8;
        char *path_val = (char *)malloc(path_cap);
        assert(path_val != NULL);
        int pn = snprintf(path_val, path_cap, "%s:%s:%s", over_entry, trunc_dir, valid_dir);
        assert(pn > 0 && (size_t)pn < path_cap);
        assert(setenv("PATH", path_val, 1) == 0);

        char found[PATH_MAX];
        memset(found, 0, sizeof(found));
        assert(search_path_for(target_name, NULL, false, found, sizeof(found)));

        char expected[PATH_MAX];
        char expected_raw[PATH_MAX];
        int en = snprintf(expected_raw, sizeof(expected_raw), "%s/%s", valid_dir, target_name);
        assert(en > 0 && (size_t)en < sizeof(expected_raw));
        assert(realpath(expected_raw, expected) != NULL);
        assert(strcmp(found, expected) == 0);

        /* Too-small output capacity must reject instead of returning a truncated path. */
        char tiny[8];
        assert(!search_path_for(target_name, NULL, false, tiny, sizeof(tiny)));
        char sibling_probe[PATH_MAX + 128];
        int sn = snprintf(sibling_probe, sizeof(sibling_probe), "%s/self", trunc_dir);
        assert(sn > 0 && (size_t)sn < sizeof(sibling_probe));
        assert(!check_sibling_in_dir(sibling_probe, target_name, NULL, false, found, sizeof(found)));
        assert(!check_sibling_in_dir(expected_raw, target_name, NULL, false, tiny, sizeof(tiny)));

        /* Overlong cache_root must safely skip sidecar I/O while computing the exact digest. */
        char digest_normal[65] = {0};
        char digest_overlong[65] = {0};
        assert(compute_compiler_digest(expected, valid_dir, digest_normal));
        assert(compute_compiler_digest(expected, over_entry, digest_overlong));
        assert(strcmp(digest_normal, digest_overlong) == 0);

        free(path_val);
        free(over_entry);
    }
#else
    (void)argc;
    (void)argv;
#endif
    printf("C_HARNESS_OK\n");
    return 0;
}
"""


class R22ThinClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="r22-thin-", dir="/tmp" if os.name != "nt" else None)
        cls.work = Path(cls._tmpdir.name)
        cls.thin_bin = cls.work / ("kova-thin.exe" if os.name == "nt" else "kova-thin")
        _compile_c(THIN_SRC, cls.thin_bin, ["-Wpedantic"])

        harness_src = cls.work / "harness.c"
        harness_src.write_text(_C_HARNESS_SOURCE, encoding="utf-8")
        cls.harness_bin = cls.work / ("harness.exe" if os.name == "nt" else "harness")
        _compile_c(harness_src, cls.harness_bin, [f"-I{THIN_SRC.parent}"])

        cls.fake_core = cls.work / "fake-kova-core"
        if os.name != "nt":
            cls.fake_core.write_text(
                "#!/bin/sh\n"
                "printf 'CORE_FALLBACK:'\n"
                "for a in \"$@\"; do printf '[%s]' \"$a\"; done\n"
                "printf '\\n'\n"
                "exit 41\n",
                encoding="utf-8",
            )
            cls.fake_core.chmod(0o755)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def _base_env(self, sock_path: Path, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
        env["KOVA_CORE_BIN"] = str(self.fake_core)
        env["KOVA_DAEMON_SOCK"] = str(sock_path)
        env["KOVA_CACHE_DIR"] = str(self.work / "cache")
        env.update(extra)
        return env

    def test_c_unit_harness_json_watch_and_oom(self) -> None:
        if os.name == "nt":
            proc = subprocess.run([str(self.harness_bin)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("C_HARNESS_OK", proc.stdout)
            return

        running_sock = self.work / "oom-running.sock"
        stopped_sock = self.work / "oom-stopped.sock"

        def _handler(req: dict):
            if req.get("op") == "status":
                return '{"ok":true,"running":true,"requests_served":1}', False
            return '{"ok":true}', False

        srv = _MockDaemonServer(running_sock, _handler)
        try:
            proc = subprocess.run(
                [str(self.harness_bin), "--oom", str(self.fake_core), str(running_sock), str(stopped_sock)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("C_HARNESS_OK", proc.stdout)
        finally:
            srv.close()

    @unittest.skipIf(os.name == "nt", "AF_UNIX mock daemon e2e tests require POSIX host")
    def test_e2e_depth_budget_and_invalid_numbers(self) -> None:
        sock = self.work / "depth-e2e.sock"
        responses: list[str] = [
            '{"ok":true,"exit_code":0,"stdout":"depth64\\n","extra":' + "[" * 63 + "1.5e-2" + "]" * 63 + "}",
            '{"ok":true,"exit_code":0,"stdout":"depth65\\n","extra":' + "[" * 64 + "1" + "]" * 64 + "}",
            '{"ok":true,"exit_code":9223372036854775808,"stdout":"overflow\\n"}',
            '{"ok":true,"exit_code":0,"extra":NaN}',
            '{"ok":true,"exit_code":0,"extra":01}',
        ]
        idx = {"n": 0}

        def _handler(_req: dict):
            r = responses[idx["n"]]
            idx["n"] += 1
            return r, False

        srv = _MockDaemonServer(sock, _handler)
        try:
            env = self._base_env(sock, KOVA_DAEMON_STRICT="1")

            # Depth 64 (1 root + 63 arrays) with valid float/exponent succeeds.
            p0 = subprocess.run([str(self.thin_bin), "check", "a.kova"], env=env, capture_output=True, text=True)
            self.assertEqual(p0.returncode, 0, p0.stdout + p0.stderr)
            self.assertEqual(p0.stdout, "depth64\n")

            # Depth 65, exit_code overflow, NaN, and leading-zero number all fail cleanly.
            for label in ("depth65", "overflow", "NaN", "leading-zero"):
                p = subprocess.run([str(self.thin_bin), "check", "a.kova"], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 1, f"{label}: {p.stdout} {p.stderr}")
                self.assertIn("invalid daemon response", p.stderr, label)
        finally:
            srv.close()

    @unittest.skipIf(os.name == "nt", "AF_UNIX mock daemon e2e tests require POSIX host")
    def test_e2e_watch_routing(self) -> None:
        sock = self.work / "watch-e2e.sock"

        def _handler(req: dict):
            argv_joined = "|".join(req.get("argv", []))
            resp = json.dumps({"ok": True, "exit_code": 0, "stdout": f"DAEMON:{argv_joined}\n"})
            return resp, False

        srv = _MockDaemonServer(sock, _handler)
        try:
            env = self._base_env(sock, KOVA_DAEMON_STRICT="1")

            # Should route to daemon
            daemon_cases = [
                ["check", "a.kova", "--watch", "--watch-once"],
                ["check", "a.kova", "--watch", "--watch-cycles=2"],
                ["check", "a.kova", "--watch", "--watch-cycles", "2"],
                ["run", "a.kova", "--", "--watch"],
            ]
            for args in daemon_cases:
                p = subprocess.run([str(self.thin_bin), *args], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, f"{args}: {p.stdout} {p.stderr}")
                self.assertTrue(p.stdout.startswith("DAEMON:"), f"{args}: {p.stdout}")

            # Should fallback to core (exit 41 from fake_core)
            fallback_cases = [
                ["check", "a.kova", "--watch"],
                ["check", "a.kova", "--watch", "--watch-cycl"],
                ["check", "a.kova", "--watch", "--watch-cyclesfoo"],
                ["check", "a.kova", "--watch", "--watch-cycles="],
                ["check", "a.kova", "--watch", "--watch-cycles"],
                ["check", "a.kova", "--watch", "--", "--watch-once"],
                ["check", "a.kova", "--watch", "--", "--watch-cycles=2"],
                ["check", "a.kova", "--watch", "--watch-cycles", "--", "--watch-once"],
            ]
            for args in fallback_cases:
                p = subprocess.run([str(self.thin_bin), *args], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 41, f"{args}: {p.stdout} {p.stderr}")
                self.assertTrue(p.stdout.startswith("CORE_FALLBACK:"), f"{args}: {p.stdout}")
        finally:
            srv.close()

    @unittest.skipIf(os.name == "nt", "AF_UNIX mock daemon e2e tests require POSIX host")
    def test_e2e_normal_exec_ping_status_stop(self) -> None:
        sock = self.work / "normal-e2e.sock"

        def _handler(req: dict):
            op = req.get("op")
            if op == "exec":
                return (
                    json.dumps(
                        {
                            "ok": True,
                            "exit_code": 7,
                            "stdout": "hello-out\n",
                            "stderr": "hello-err\n",
                            "future_metrics": {"latency_ms": 1.25e-1, "tags": ["a", 2]},
                        }
                    ),
                    False,
                )
            if op == "status":
                return json.dumps({"ok": True, "running": True, "requests_served": 3}), False
            if op == "stop":
                return json.dumps({"ok": True, "stopping": True}), True
            if op == "ping":
                return json.dumps({"ok": True, "extra": [1, 2.5, 3e4]}), False
            return json.dumps({"ok": False, "error": "unknown op"}), False

        srv = _MockDaemonServer(sock, _handler)
        try:
            env = self._base_env(sock, KOVA_DAEMON_STRICT="1")

            # exec
            p_exec = subprocess.run([str(self.thin_bin), "check", "a.kova"], env=env, capture_output=True, text=True)
            self.assertEqual(p_exec.returncode, 7, p_exec.stdout + p_exec.stderr)
            self.assertEqual(p_exec.stdout, "hello-out\n")
            self.assertEqual(p_exec.stderr, "hello-err\n")

            # status running (text & json)
            p_st_txt = subprocess.run(
                [str(self.thin_bin), "daemon", "status", "--socket", str(sock)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_st_txt.returncode, 0)
            self.assertEqual(p_st_txt.stdout, f"kova daemon running ({sock})\n")

            p_st_json = subprocess.run(
                [str(self.thin_bin), "daemon", "status", "--socket", str(sock), "--json"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_st_json.returncode, 0)
            st_obj = json.loads(p_st_json.stdout)
            self.assertTrue(st_obj["running"])
            self.assertEqual(st_obj["requests_served"], 3)

            # stop (json) -> removes socket
            p_stop = subprocess.run(
                [str(self.thin_bin), "daemon", "stop", "--socket", str(sock), "--json"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_stop.returncode, 0)
            stop_obj = json.loads(p_stop.stdout)
            self.assertTrue(stop_obj["ok"])
            self.assertTrue(stop_obj["stopped"])
            self.assertFalse(stop_obj["running"])
            self.assertEqual(stop_obj["socket"], str(sock))

            # status stopped (text & json)
            p_stopped_txt = subprocess.run(
                [str(self.thin_bin), "daemon", "status", "--socket", str(sock)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_stopped_txt.returncode, 0)
            self.assertEqual(p_stopped_txt.stdout, f"kova daemon stopped ({sock})\n")

            p_stopped_json = subprocess.run(
                [str(self.thin_bin), "daemon", "status", "--socket", str(sock), "--json"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_stopped_json.returncode, 0)
            stopped_obj = json.loads(p_stopped_json.stdout)
            self.assertTrue(stopped_obj["ok"])
            self.assertFalse(stopped_obj["running"])
            self.assertEqual(stopped_obj["protocol_version"], 1)
            self.assertEqual(stopped_obj["sessions"], [])
        finally:
            srv.close()


    @unittest.skipIf(os.name == "nt", "PATH_MAX truncation decoy layout requires POSIX deep paths")
    def test_overlong_path_truncation_and_cache_dir_bounds(self) -> None:
        # Build a nested directory whose length is close to PATH_MAX so
        # "<dir>/<target_name>" overflows PATH_MAX and truncates to "<dir>/kova_".
        target_name = "kova_long_target_binary_name"
        decoy_prefix = "kova_"
        path_max = os.pathconf(str(self.work), "PC_PATH_MAX")
        if path_max <= 0 or path_max > 8192:
            path_max = 4096

        deep = self.work / "trunc"
        deep.mkdir(exist_ok=True)
        # Target directory length so that len(dir) + 1 + len(decoy_prefix) == path_max - 1
        # (snprintf truncates at path_max - 1 bytes plus NUL).
        desired_dir_len = path_max - 1 - 1 - len(decoy_prefix)
        while len(str(deep)) < desired_dir_len:
            rem = desired_dir_len - len(str(deep)) - 1
            if rem <= 0:
                break
            seg = "d" * min(rem, 200)
            deep = deep / seg
            deep.mkdir(exist_ok=True)
        self.assertEqual(len(str(deep)), desired_dir_len)

        decoy = deep / decoy_prefix
        decoy.write_text("#!/bin/sh\necho DECOY_HIT\nexit 99\n", encoding="utf-8")
        decoy.chmod(0o755)

        valid_dir = self.work / "valid_path_dir"
        valid_dir.mkdir(exist_ok=True)
        valid_target = valid_dir / target_name
        valid_target.write_text("#!/bin/sh\necho VALID_HIT\nexit 0\n", encoding="utf-8")
        valid_target.chmod(0o755)

        proc = subprocess.run(
            [str(self.harness_bin), "--path-bounds", str(deep), str(valid_dir), target_name],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("C_HARNESS_OK", proc.stdout)

        # Also exercise the compiled thin client binary with an overlong KOVA_CACHE_DIR
        # and an overlong PATH prefix ahead of a valid kova-core directory.
        core_dir = self.work / "valid_core_path"
        core_dir.mkdir(exist_ok=True)
        core_bin = core_dir / "kova-core"
        core_bin.write_text(
            "#!/bin/sh\nprintf 'CORE_FROM_PATH\n'\nexit 43\n",
            encoding="utf-8",
        )
        core_bin.chmod(0o755)

        overlong_seg = "/" + ("x" * (path_max + 64))
        env = {k: v for k, v in os.environ.items() if not k.startswith("KOVA_")}
        env["PATH"] = os.pathsep.join([overlong_seg, str(core_dir), os.environ.get("PATH", "")])
        env["KOVA_CACHE_DIR"] = overlong_seg
        env["KOVA_NO_DAEMON"] = "1"

        p = subprocess.run(
            [str(self.thin_bin), "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, 43, p.stdout + p.stderr)
        self.assertEqual(p.stdout, "CORE_FROM_PATH\n")


if __name__ == "__main__":
    unittest.main()
