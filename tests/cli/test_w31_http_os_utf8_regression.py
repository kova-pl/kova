"""Regression tests for invalid UTF-8 env/query/SSE boundaries (W31)."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="raw non-UTF-8 POSIX env/argv bytes test")
def test_os_env_get_rejects_invalid_utf8_and_preserves_valid_utf8(kova, tmp_path):
    source = kova.source(
        "os_env_utf8.kova",
        """import std.os.{home_dir, temp_dir}

fn main() {
    match home_dir() {
        Some(h) => println("HOME=" + h),
        None => println("HOME=NONE"),
    }
    println("TMP=" + temp_dir())
}
""",
    )
    binary = tmp_path / "os_env_utf8_bin"
    kova.run("build", source, "-o", binary)

    # 1. Invalid UTF-8 in HOME -> home_dir() == None; invalid UTF-8 in TMPDIR -> temp_dir() == "/tmp".
    bad_env = os.environb.copy()
    bad_env[b"HOME"] = b"\xff/user"
    bad_env[b"TMPDIR"] = b"\x80/tmp"
    res_bad = subprocess.run([str(binary)], env=bad_env, capture_output=True, check=True)
    assert res_bad.stdout.decode("utf-8") == "HOME=NONE\nTMP=/tmp\n"

    # 2. Valid UTF-8 including non-ASCII paths -> exact equality.
    good_env = os.environb.copy()
    good_env[b"HOME"] = "/tmp/测试-home".encode("utf-8")
    good_env[b"TMPDIR"] = "/tmp/测试-tmp".encode("utf-8")
    res_good = subprocess.run([str(binary)], env=good_env, capture_output=True, check=True)
    assert res_good.stdout.decode("utf-8") == "HOME=/tmp/测试-home\nTMP=/tmp/测试-tmp\n"


@pytest.mark.skipif(sys.platform == "win32", reason="raw non-UTF-8 POSIX argv bytes test")
def test_http_query_and_sse_reject_invalid_utf8_under_sanitize_mem(kova, tmp_path):
    source = kova.source(
        "http_sse_utf8.kova",
        """import std.http.{HttpErr, SseEvent, parse_query_param}
import std.os.{args}

fn main() {
    let argv = args()
    assert_eq(argv.len(), 5)
    let bad_val_query = argv.iter_get(1)
    let bad_key_query = argv.iter_get(2)
    let bad_key = argv.iter_get(3)
    let bad_sse_id = argv.iter_get(4)

    // Unescaped invalid UTF-8 value and key must return None.
    assert_eq(parse_query_param(bad_val_query, "k"), None)
    assert_eq(parse_query_param(bad_key_query, bad_key), None)

    // Invalid UTF-8 in SseEvent.format (both filtered and fast path) must return Err(HttpErr.Malformed) without leaking.
    let filtered = SseEvent.data_only("ok").with_id(bad_sse_id)
    match filtered.format() {
        Ok(_) => assert_msg(false, "expected Err(HttpErr.Malformed) for filtered invalid UTF-8 id"),
        Err(e) => assert_eq(e, HttpErr.Malformed),
    }
    let clean_path = SseEvent.data_only(bad_key)
    match clean_path.format() {
        Ok(_) => assert_msg(false, "expected Err(HttpErr.Malformed) for invalid UTF-8 data"),
        Err(e) => assert_eq(e, HttpErr.Malformed),
    }
    println("OK")
}
""",
    )
    binary = tmp_path / "http_sse_utf8_bin"
    kova.run("build", "--sanitize=mem", source, "-o", binary)

    res = subprocess.run(
        [
            os.fsencode(binary),
            b"k=abc\xffdef",
            b"bad\xffkey=1",
            b"bad\xffkey",
            b"id\n\xffbad",
        ],
        capture_output=True,
        check=True,
    )
    assert res.stdout.decode("utf-8") == "OK\n"
