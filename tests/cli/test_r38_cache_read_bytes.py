"""Regression tests for BuildCacheFs.read_bytes avoiding offset-0 restarts (R38 PR-09)."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BUILD_CAS = ROOT / "compiler" / "build_cas.kova"
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


PREAD_INTERPOSER_C = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <unistd.h>

static void write_log_line(const char *line) {
    int saved_errno = errno;
    const char *path = getenv("KOVA_PREAD_LOG");
    if (path && path[0]) {
        FILE *fp = fopen(path, "a");
        if (fp) {
            fputs(line, fp);
            fclose(fp);
        }
    }
    errno = saved_errno;
}

__attribute__((constructor))
static void pread_interposer_init(void) {
    write_log_line("# loaded\n");
}

static void log_pread(const char *tag, off_t offset, size_t count, ssize_t ret) {
    int saved_errno = errno;
    const char *active = getenv("KOVA_PREAD_ACTIVE");
    if (active && strcmp(active, "1") == 0) {
        const char *path = getenv("KOVA_PREAD_LOG");
        if (path && path[0]) {
            FILE *fp = fopen(path, "a");
            if (fp) {
                fprintf(fp, "%s %lld %zu %lld\n", tag, (long long)offset, count, (long long)ret);
                fclose(fp);
            }
        }
    }
    errno = saved_errno;
}

ssize_t pread(int fd, void *buf, size_t count, off_t offset) {
    static ssize_t (*real_pread)(int, void *, size_t, off_t) = NULL;
    if (!real_pread) {
        int saved_errno = errno;
        real_pread = dlsym(RTLD_NEXT, "pread");
        errno = saved_errno;
    }
    ssize_t ret = real_pread(fd, buf, count, offset);
    log_pread("pread", offset, count, ret);
    return ret;
}

ssize_t pread64(int fd, void *buf, size_t count, off64_t offset) {
    static ssize_t (*real_pread64)(int, void *, size_t, off64_t) = NULL;
    if (!real_pread64) {
        int saved_errno = errno;
        real_pread64 = dlsym(RTLD_NEXT, "pread64");
        errno = saved_errno;
    }
    ssize_t ret = real_pread64(fd, buf, count, offset);
    log_pread("pread64", (off_t)offset, count, ret);
    return ret;
}
"""


HARNESS_SOURCE = r"""package kova_stage1

import stage1.build_cas.{
    BuildCacheFs,
    build_cache_read_bytes_chunked,
    build_cas_close,
    build_cas_get,
    build_cas_open,
    build_cas_path,
    build_cas_put,
    keel_env_get,
}
import stage1.runtime_abi.{i64_text, keel_rt_set_env}
import stage1.storage.bytes.{DomainBytes}

fn emit_bool(label: String, value: bool) {
    println("BOOL:" + label + "=" + (if value { "1" } else { "0" }))
}

fn emit_i64(label: String, value: i64) {
    println("I64:" + label + "=" + i64_text(value))
}

fn emit_str(label: String, value: String) {
    println("STR:" + label + "=" + value)
}

fn trace_begin() {
    unsafe { keel_rt_set_env("KOVA_PREAD_ACTIVE", "1") }
}

fn trace_end() {
    unsafe { keel_rt_set_env("KOVA_PREAD_ACTIVE", "0") }
}

fn make_pattern(size: i64, seed: i64) -> DomainBytes {
    let buf = DomainBytes.try_with_capacity(size) catch {
        assert_msg(false, "failed to allocate pattern buffer")
        return DomainBytes.new()
    }
    let mut i: i64 = 0
    while i < size {
        let byte_val: u8 = builtin.truncate[u8]((i * 31 + seed) & 255)
        let _ = buf.push_byte(byte_val)
        i += 1
    }
    return buf
}

fn verify_pattern(data: DomainBytes, expected_len: i64, seed: i64) -> bool {
    if data.len() != expected_len { return false }
    let mut i: i64 = 0
    while i < expected_len {
        let expected: u8 = builtin.truncate[u8]((i * 31 + seed) & 255)
        let actual = data.at(i) ?? { return false }
        if actual != expected { return false }
        i += 1
    }
    return true
}

fn write_fixture(fs: BuildCacheFs, name: String, size: i64, seed: i64) {
    let payload = make_pattern(size, seed)
    defer payload.drop()
    fs.write_bytes_atomic(name, payload) catch {
        assert_msg(false, "failed to write fixture " + name)
    }
}

fn run_single_mode(fs: BuildCacheFs, mode: String) {
    if mode == "stat_4k" {
        trace_begin()
        let res = fs.read_bytes("f4k.bin", 4096)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                emit_bool("valid", verify_pattern(data, 4096, 17))
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
    if mode == "stat_4k_plus_1" {
        trace_begin()
        let res = fs.read_bytes("f4k1.bin", 8192)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                emit_bool("valid", verify_pattern(data, 4097, 29))
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
    if mode == "stat_large" {
        trace_begin()
        let res = fs.read_bytes("flarge.bin", 262144)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                emit_bool("valid", verify_pattern(data, 131072, 43))
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
    if mode == "stat_over_limit" {
        trace_begin()
        let res = fs.read_bytes("f4k1.bin", 4096)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
    if mode == "chunked_4k" {
        let buf = DomainBytes.try_with_capacity(4096) catch {
            emit_bool("ok", false)
            return
        }
        trace_begin()
        let res = build_cache_read_bytes_chunked(fs.handle, "f4k.bin", 4096, buf, 0)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                emit_bool("valid", verify_pattern(data, 4096, 17))
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
    if mode == "chunked_4k_plus_1" {
        let buf = DomainBytes.try_with_capacity(4096) catch {
            emit_bool("ok", false)
            return
        }
        trace_begin()
        let res = build_cache_read_bytes_chunked(fs.handle, "f4k1.bin", 8192, buf, 0)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                emit_bool("valid", verify_pattern(data, 4097, 29))
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
    if mode == "chunked_large" {
        let buf = DomainBytes.try_with_capacity(4096) catch {
            emit_bool("ok", false)
            return
        }
        trace_begin()
        let res = build_cache_read_bytes_chunked(fs.handle, "flarge.bin", 262144, buf, 0)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                emit_bool("valid", verify_pattern(data, 131072, 43))
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
    if mode == "chunked_over_limit" {
        let buf = DomainBytes.try_with_capacity(4096) catch {
            emit_bool("ok", false)
            return
        }
        trace_begin()
        let res = build_cache_read_bytes_chunked(fs.handle, "f4k1.bin", 4096, buf, 0)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
    if mode == "chunked_resume_nonzero" {
        let buf = make_pattern(1024, 29)
        trace_begin()
        let res = build_cache_read_bytes_chunked(fs.handle, "f4k1.bin", 8192, buf, 1024)
        trace_end()
        match res {
            Ok(data) => {
                emit_bool("ok", true)
                emit_i64("len", data.len())
                emit_bool("valid", verify_pattern(data, 4097, 29))
                data.drop()
            },
            Err(err) => {
                emit_bool("ok", false)
                emit_str("err", err)
            },
        }
        return
    }
}

fn run_all_suite(root: String, fs: BuildCacheFs) {
    // 0-byte empty file
    match fs.read_bytes("f0.bin", 0) {
        Ok(data) => {
            emit_bool("empty_ok", true)
            emit_i64("empty_len", data.len())
            data.drop()
        },
        Err(_) => { emit_bool("empty_ok", false) },
    }
    // 4 KiB exact
    match fs.read_bytes("f4k.bin", 4096) {
        Ok(data) => {
            emit_bool("f4k_ok", verify_pattern(data, 4096, 17))
            emit_i64("f4k_len", data.len())
            data.drop()
        },
        Err(_) => { emit_bool("f4k_ok", false) },
    }
    // 4 KiB + 1
    match fs.read_bytes("f4k1.bin", 4097) {
        Ok(data) => {
            emit_bool("f4k1_ok", verify_pattern(data, 4097, 29))
            emit_i64("f4k1_len", data.len())
            data.drop()
        },
        Err(_) => { emit_bool("f4k1_ok", false) },
    }
    // Large file (128 KiB)
    match fs.read_bytes("flarge.bin", 262144) {
        Ok(data) => {
            emit_bool("large_ok", verify_pattern(data, 131072, 43))
            emit_i64("large_len", data.len())
            data.drop()
        },
        Err(_) => { emit_bool("large_ok", false) },
    }
    // i64::MAX limit boundary (must not overflow request or misreport OOM)
    match fs.read_bytes("f4k.bin", 9223372036854775807) {
        Ok(data) => {
            emit_bool("max_limit_ok", verify_pattern(data, 4096, 17))
            data.drop()
        },
        Err(_) => { emit_bool("max_limit_ok", false) },
    }
    // Over limit (4 KiB + 1 with limit 4 KiB)
    match fs.read_bytes("f4k1.bin", 4096) {
        Ok(data) => {
            emit_bool("over_limit_rejected", false)
            data.drop()
        },
        Err(err) => {
            emit_bool("over_limit_rejected", true)
            emit_str("over_limit_err", err)
        },
    }
    // Negative limit
    match fs.read_bytes("f0.bin", -1) {
        Ok(data) => {
            emit_bool("neg_limit_rejected", false)
            data.drop()
        },
        Err(err) => {
            emit_bool("neg_limit_rejected", true)
            emit_str("neg_limit_err", err)
        },
    }
    // Missing file I/O error
    match fs.read_bytes("does_not_exist.bin", 4096) {
        Ok(data) => {
            emit_bool("missing_err", false)
            data.drop()
        },
        Err(err) => {
            emit_bool("missing_err", true)
            emit_str("missing_err_msg", err)
        },
    }
    // Chunked fallback path: 0, 4 KiB, 4 KiB + 1, 128 KiB, over limit
    let b0 = DomainBytes.try_with_capacity(1) catch { return }
    match build_cache_read_bytes_chunked(fs.handle, "f0.bin", 0, b0, 0) {
        Ok(data) => {
            emit_bool("chunked_empty_ok", data.len() == 0)
            data.drop()
        },
        Err(_) => { emit_bool("chunked_empty_ok", false) },
    }
    let b4k = DomainBytes.try_with_capacity(4096) catch { return }
    match build_cache_read_bytes_chunked(fs.handle, "f4k.bin", 4096, b4k, 0) {
        Ok(data) => {
            emit_bool("chunked_4k_ok", verify_pattern(data, 4096, 17))
            emit_i64("chunked_4k_len", data.len())
            data.drop()
        },
        Err(_) => { emit_bool("chunked_4k_ok", false) },
    }
    let b4k1 = DomainBytes.try_with_capacity(4096) catch { return }
    match build_cache_read_bytes_chunked(fs.handle, "f4k1.bin", 4097, b4k1, 0) {
        Ok(data) => {
            emit_bool("chunked_4k1_ok", verify_pattern(data, 4097, 29))
            emit_i64("chunked_4k1_len", data.len())
            data.drop()
        },
        Err(_) => { emit_bool("chunked_4k1_ok", false) },
    }
    let blarge = DomainBytes.try_with_capacity(4096) catch { return }
    match build_cache_read_bytes_chunked(fs.handle, "flarge.bin", 262144, blarge, 0) {
        Ok(data) => {
            emit_bool("chunked_large_ok", verify_pattern(data, 131072, 43))
            emit_i64("chunked_large_len", data.len())
            data.drop()
        },
        Err(_) => { emit_bool("chunked_large_ok", false) },
    }
    let bmax = DomainBytes.try_with_capacity(4096) catch { return }
    match build_cache_read_bytes_chunked(fs.handle, "f4k.bin", 9223372036854775807, bmax, 0) {
        Ok(data) => {
            emit_bool("chunked_max_limit_ok", verify_pattern(data, 4096, 17))
            data.drop()
        },
        Err(_) => { emit_bool("chunked_max_limit_ok", false) },
    }
    let bover = DomainBytes.try_with_capacity(4096) catch { return }
    match build_cache_read_bytes_chunked(fs.handle, "f4k1.bin", 4096, bover, 0) {
        Ok(data) => {
            emit_bool("chunked_over_rejected", false)
            data.drop()
        },
        Err(err) => {
            emit_bool("chunked_over_rejected", true)
            emit_str("chunked_over_err", err)
        },
    }
    // Resume from non-zero start_offset (mirrors post-stat concurrent file growth)
    let bresume = make_pattern(1024, 29)
    match build_cache_read_bytes_chunked(fs.handle, "f4k1.bin", 8192, bresume, 1024) {
        Ok(data) => {
            emit_bool("chunked_resume_ok", verify_pattern(data, 4097, 29))
            emit_i64("chunked_resume_len", data.len())
            data.drop()
        },
        Err(_) => { emit_bool("chunked_resume_ok", false) },
    }
    // Defensive rejection when start_offset != data.len()
    let bmismatch = DomainBytes.try_with_capacity(64) catch { return }
    match build_cache_read_bytes_chunked(fs.handle, "f4k1.bin", 8192, bmismatch, 16) {
        Ok(data) => {
            emit_bool("chunked_mismatch_rejected", false)
            data.drop()
        },
        Err(err) => {
            emit_bool("chunked_mismatch_rejected", true)
            emit_str("chunked_mismatch_err", err)
        },
    }

    // CAS round-trip and BLAKE3 integrity verification
    let cas_dir = root + "/cas_store"
    let cache = build_cas_open(cas_dir) catch {
        emit_bool("cas_open_ok", false)
        return
    }
    defer build_cas_close(cache)
    emit_bool("cas_open_ok", true)

    let blob = make_pattern(65537, 91)
    defer blob.drop()
    let digest = build_cas_put(cache, blob) catch {
        emit_bool("cas_put_ok", false)
        return
    }
    emit_bool("cas_put_ok", true)

    match build_cas_get(cache, digest) {
        Ok(Some(got)) => {
            emit_bool("cas_get_ok", verify_pattern(got, 65537, 91))
            emit_i64("cas_get_len", got.len())
            got.drop()
        },
        _ => { emit_bool("cas_get_ok", false) },
    }

    // Corrupt the stored blob on disk and ensure build_cas_get rejects it (returns Ok(None))
    let bad = make_pattern(65537, 92)
    defer bad.drop()
    cache.fs.write_bytes_atomic(build_cas_path(digest), bad) catch {
        emit_bool("cas_corrupt_write", false)
        return
    }
    emit_bool("cas_corrupt_write", true)
    match build_cas_get(cache, digest) {
        Ok(None) => { emit_bool("cas_corrupt_rejected", true) },
        Ok(Some(got)) => {
            emit_bool("cas_corrupt_rejected", false)
            got.drop()
        },
        Err(_) => { emit_bool("cas_corrupt_rejected", false) },
    }
}

fn main() {
    let root = unsafe { keel_env_get("KOVA_TEST_CAS_DIR") }
    assert_msg(root != "", "KOVA_TEST_CAS_DIR must be set")
    let fs = BuildCacheFs.open(root) catch {
        assert_msg(false, "cannot open fixture dir")
        return
    }
    defer fs.destroy()
    let mode = unsafe { keel_env_get("KOVA_TEST_MODE") }
    if mode == "setup" {
        write_fixture(fs, "f0.bin", 0, 0)
        write_fixture(fs, "f4k.bin", 4096, 17)
        write_fixture(fs, "f4k1.bin", 4097, 29)
        write_fixture(fs, "flarge.bin", 131072, 43)
        emit_bool("setup_ok", true)
        return
    }
    if mode == "" || mode == "all" {
        run_all_suite(root, fs)
        return
    }
    run_single_mode(fs, mode)
}
"""


STRACE_PREAD_RE = re.compile(
    r"^(?:\[pid\s+\d+\]\s+)?pread(?:64)?\(\d+,\s*.*,\s*(\d+),\s*(\d+)\)\s*=\s*(-?\d+)"
)


def _extract_method(source: str, signature_prefix: str) -> str:
    idx = source.find(signature_prefix)
    assert idx != -1, f"signature {signature_prefix!r} not found in {BUILD_CAS}"
    brace_start = source.find("{", idx)
    assert brace_start != -1
    depth = 0
    for pos in range(brace_start, len(source)):
        ch = source[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[idx : pos + 1]
    raise AssertionError(f"unbalanced braces for {signature_prefix!r}")


def _parse_output(stdout: str) -> tuple[dict[str, bool], dict[str, int], dict[str, str]]:
    bools: dict[str, bool] = {}
    ints: dict[str, int] = {}
    strs: dict[str, str] = {}
    for line in stdout.splitlines():
        if line.startswith("BOOL:"):
            key, val = line[len("BOOL:") :].split("=", 1)
            bools[key] = val == "1"
        elif line.startswith("I64:"):
            key, val = line[len("I64:") :].split("=", 1)
            ints[key] = int(val)
        elif line.startswith("STR:"):
            key, val = line[len("STR:") :].split("=", 1)
            strs[key] = val
    return bools, ints, strs


def _parse_pread_log(log_path: Path) -> tuple[bool, list[tuple[int, int, int]]]:
    if not log_path.is_file():
        return False, []
    loaded = False
    records: list[tuple[int, int, int]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped == "# loaded":
            loaded = True
            continue
        parts = stripped.split()
        if len(parts) == 4 and parts[0] in ("pread", "pread64"):
            records.append((int(parts[1]), int(parts[2]), int(parts[3])))
    return loaded, records


def _parse_strace_pread_log(log_path: Path) -> list[tuple[int, int, int]]:
    if not log_path.is_file():
        return []
    records: list[tuple[int, int, int]] = []
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = STRACE_PREAD_RE.match(line.strip())
        if match:
            count = int(match.group(1))
            offset = int(match.group(2))
            ret = int(match.group(3))
            records.append((offset, count, ret))
    return records


class CacheReadBytesSourceContractTests(unittest.TestCase):
    def test_read_bytes_uses_stat_fast_path_and_never_restarts_from_offset_zero(self) -> None:
        source = BUILD_CAS.read_text(encoding="utf-8")
        read_fn = _extract_method(
            source, "pub fn read_bytes(self, path: String, limit: i64) -> Result[DomainBytes, String]"
        )
        chunked_fn = _extract_method(
            source, "pub fn build_cache_read_bytes_chunked("
        )

        # Stage-1 bootstrap compatibility: must not reference keel_fs_stream_* symbols
        # (which only exist in runtime/fs/c_abi_exports.kova, not bootstrap seed stubs).
        self.assertNotIn("keel_fs_stream_open", source)
        self.assertNotIn("keel_fs_stream_metadata", source)
        self.assertNotIn("keel_fs_stream_drop", source)
        self.assertIn("keel_osfs_as_fs", source)
        self.assertIn("keel_pal_fs_callback_slot", source)

        # Must query exact file size first and reject oversized blobs before reading.
        self.assertIn("build_cache_fs_stat_size(", read_fn)
        self.assertIn("stat_size > limit", read_fn)
        # Must fail explicitly on short reads against stat_size and guard got > request.
        self.assertIn("got < stat_size", read_fn)
        self.assertIn("got > request", read_fn)
        # Must not contain a retry-from-zero loop in read_bytes.
        self.assertNotIn("while true", read_fn)
        self.assertIn("build_cache_read_bytes_chunked(", read_fn)

        # Chunked fallback must enforce start_offset == data.len(), advance offset
        # cumulatively, and reserve in place.
        self.assertIn("start_offset != data.len()", chunked_fn)
        self.assertIn("data.reserve(", chunked_fn)
        self.assertIn("offset += got", chunked_fn)
        self.assertIn("builtin.lossy_to[u64](offset)", chunked_fn)
        self.assertIsNone(
            re.search(r"keel_osfs_read_at_bytes\([^)]*,\s*0\s*,", chunked_fn),
            "chunked fallback must never pass a hardcoded offset 0 to keel_osfs_read_at_bytes",
        )

    def test_cas_get_preserves_blake3_integrity_check(self) -> None:
        source = BUILD_CAS.read_text(encoding="utf-8")
        cas_get = _extract_method(
            source, "pub fn build_cas_get(cache: BuildCas, digest: String) -> Result[Option[DomainBytes], String]"
        )
        self.assertIn("build_cache_blob_valid(digest, data)", cas_get)
        self.assertIn("cache.fs.read_bytes(path, 268435456)", cas_get)

    def test_pread_and_strace_log_parsers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-r38-log-parse-") as tmp:
            log = Path(tmp) / "pread.log"
            log.write_text("# loaded\npread 0 4096 4096\npread64 4096 1 0\n", encoding="utf-8")
            loaded, records = _parse_pread_log(log)
            self.assertTrue(loaded)
            self.assertEqual(records, [(0, 4096, 4096), (4096, 1, 0)])

            unloaded_log = Path(tmp) / "empty.log"
            unloaded_log.write_text("", encoding="utf-8")
            loaded_empty, empty_records = _parse_pread_log(unloaded_log)
            self.assertFalse(loaded_empty)
            self.assertEqual(empty_records, [])

            strace_log = Path(tmp) / "strace.log"
            strace_log.write_text(
                'pread64(3, "a, 1, 2", 4097, 0) = 4096\n'
                '[pid 1234] pread(3, "", 1, 4096) = 0\n'
                '+++ exited with 0 +++\n',
                encoding="utf-8",
            )
            self.assertEqual(
                _parse_strace_pread_log(strace_log),
                [(0, 4097, 4096), (4096, 1, 0)],
            )


class CacheReadBytesRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not COMPILER.is_file():
            raise unittest.SkipTest(f"built kova binary is unavailable ({COMPILER})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="kova-r38-cache-read-bytes-")
        cls.build_root = Path(cls._build_dir.name).resolve()
        cls.fixture_dir = cls.build_root / "fixtures"
        cls.fixture_dir.mkdir(parents=True, exist_ok=True)
        cls.build_env = dict(
            os.environ,
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
            KOVA_CACHE_DIR=str(cls.build_root / "compiler-cache"),
        )
        link_args: list[str] = []
        for candidate_dir in (COMPILER.parent, COMPILER.parent.parent):
            for obs_stub in (
                candidate_dir / "libkeel_rt_obs_stub.a",
                candidate_dir / "lib" / "libkeel_rt_obs_stub.a",
            ):
                if obs_stub.is_file():
                    link_args.append(f"--link-lib={obs_stub}")
                    break
            if link_args:
                break

        src = cls.build_root / "r38_cache_read_bytes_harness.kova"
        src.write_text(HARNESS_SOURCE, encoding="utf-8")
        cls.harness = cls.build_root / f"r38_cache_read_bytes_harness{EXE}"
        result = subprocess.run(
            [str(COMPILER), "build", str(src), "-o", str(cls.harness), "-O2", *link_args],
            cwd=cls.build_root,
            env=cls.build_env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        if result.returncode != 0 or not cls.harness.is_file():
            raise AssertionError(
                f"Failed to build R38 cache read_bytes harness:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

        # Build optional Linux pread interposer to observe exact OS read offsets.
        cls.interposer: Path | None = None
        cls.strace_bin: str | None = shutil.which("strace") if sys.platform.startswith("linux") else None
        if sys.platform.startswith("linux"):
            cc = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
            if cc:
                c_src = cls.build_root / "pread_interposer.c"
                so_out = cls.build_root / "libpread_interposer.so"
                c_src.write_text(PREAD_INTERPOSER_C, encoding="utf-8")
                cc_res = subprocess.run(
                    [cc, "-shared", "-fPIC", "-O2", str(c_src), "-o", str(so_out), "-ldl"],
                    cwd=cls.build_root,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if cc_res.returncode == 0 and so_out.is_file():
                    cls.interposer = so_out

        # Populate fixture files directly with deterministic byte patterns.
        def _pattern(size: int, seed: int) -> bytes:
            return bytes(((i * 31 + seed) & 255) for i in range(size))

        (cls.fixture_dir / "f0.bin").write_bytes(b"")
        (cls.fixture_dir / "f4k.bin").write_bytes(_pattern(4096, 17))
        (cls.fixture_dir / "f4k1.bin").write_bytes(_pattern(4097, 29))
        (cls.fixture_dir / "flarge.bin").write_bytes(_pattern(131072, 43))

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_build_dir"):
            cls._build_dir.cleanup()

    @classmethod
    def _run_mode(
        cls, mode: str
    ) -> tuple[dict[str, bool], dict[str, int], dict[str, str]]:
        env = dict(
            cls.build_env,
            KOVA_TEST_CAS_DIR=str(cls.fixture_dir),
            KOVA_TEST_MODE=mode,
        )
        run = subprocess.run(
            [str(cls.harness)],
            cwd=cls.build_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"Harness failed in mode={mode} (rc={run.returncode}):\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}"
            )
        return _parse_output(run.stdout)

    def _run_mode_traced(
        self, mode: str
    ) -> tuple[dict[str, bool], dict[str, int], dict[str, str], list[tuple[int, int, int]]]:
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux pread tracing unavailable on this platform")

        env = dict(
            self.build_env,
            KOVA_TEST_CAS_DIR=str(self.fixture_dir),
            KOVA_TEST_MODE=mode,
            KOVA_PREAD_ACTIVE="0",
        )
        log_path = self.build_root / f"pread_{mode}.log"
        if log_path.exists():
            log_path.unlink()

        if self.interposer is not None:
            preload_env = dict(env)
            existing_preload = preload_env.get("LD_PRELOAD", "")
            preload_env["LD_PRELOAD"] = (
                f"{self.interposer}:{existing_preload}"
                if existing_preload
                else str(self.interposer)
            )
            preload_env["KOVA_PREAD_LOG"] = str(log_path)
            run = subprocess.run(
                [str(self.harness)],
                cwd=self.build_root,
                env=preload_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if run.returncode != 0:
                raise AssertionError(
                    f"Harness failed in mode={mode} (rc={run.returncode}):\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}"
                )
            loaded, records = _parse_pread_log(log_path)
            if loaded:
                bools, ints, strs = _parse_output(run.stdout)
                return bools, ints, strs, records

        # Static musl binaries ignore LD_PRELOAD; fall back to strace when available.
        if self.strace_bin is not None:
            strace_log = self.build_root / f"strace_{mode}.log"
            if strace_log.exists():
                strace_log.unlink()
            run = subprocess.run(
                [
                    self.strace_bin,
                    "-o",
                    str(strace_log),
                    "-e",
                    "trace=pread64,pread",
                    str(self.harness),
                ],
                cwd=self.build_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if run.returncode == 0 and strace_log.is_file():
                bools, ints, strs = _parse_output(run.stdout)
                return bools, ints, strs, _parse_strace_pread_log(strace_log)

        self.skipTest(
            "pread tracing unavailable (static binary ignores LD_PRELOAD and strace is unavailable or blocked)"
        )

    def test_read_bytes_boundaries_errors_and_cas_integrity(self) -> None:
        bools, ints, strs = self._run_mode("all")

        self.assertTrue(bools["empty_ok"])
        self.assertEqual(ints["empty_len"], 0)

        self.assertTrue(bools["f4k_ok"])
        self.assertEqual(ints["f4k_len"], 4096)

        self.assertTrue(bools["f4k1_ok"])
        self.assertEqual(ints["f4k1_len"], 4097)

        self.assertTrue(bools["large_ok"])
        self.assertEqual(ints["large_len"], 131072)

        self.assertTrue(bools["max_limit_ok"])

        self.assertTrue(bools["over_limit_rejected"])
        self.assertIn("limit", strs["over_limit_err"])

        self.assertTrue(bools["neg_limit_rejected"])
        self.assertIn("limit", strs["neg_limit_err"])

        self.assertTrue(bools["missing_err"])
        self.assertIn("cannot read CAS bytes", strs["missing_err_msg"])

        # Chunked cumulative-offset fallback path
        self.assertTrue(bools["chunked_empty_ok"])
        self.assertTrue(bools["chunked_4k_ok"])
        self.assertEqual(ints["chunked_4k_len"], 4096)
        self.assertTrue(bools["chunked_4k1_ok"])
        self.assertEqual(ints["chunked_4k1_len"], 4097)
        self.assertTrue(bools["chunked_large_ok"])
        self.assertEqual(ints["chunked_large_len"], 131072)
        self.assertTrue(bools["chunked_max_limit_ok"])
        self.assertTrue(bools["chunked_over_rejected"])
        self.assertIn("limit", strs["chunked_over_err"])

        # Non-zero start_offset resume & start_offset != data.len() defensive guard
        self.assertTrue(bools["chunked_resume_ok"])
        self.assertEqual(ints["chunked_resume_len"], 4097)
        self.assertTrue(bools["chunked_mismatch_rejected"])
        self.assertIn("cannot read CAS bytes", strs["chunked_mismatch_err"])

        # CAS put/get + corruption rejection
        self.assertTrue(bools["cas_open_ok"])
        self.assertTrue(bools["cas_put_ok"])
        self.assertTrue(bools["cas_get_ok"])
        self.assertEqual(ints["cas_get_len"], 65537)
        self.assertTrue(bools["cas_corrupt_write"])
        self.assertTrue(bools["cas_corrupt_rejected"])

    def test_stat_fast_path_reads_once_without_restarting_at_zero(self) -> None:
        for mode, expected_len in (
            ("stat_4k", 4096),
            ("stat_4k_plus_1", 4097),
            ("stat_large", 131072),
        ):
            bools, ints, _, records = self._run_mode_traced(mode)
            self.assertTrue(bools["ok"], f"{mode} failed")
            self.assertEqual(ints["len"], expected_len)
            self.assertTrue(bools["valid"], f"{mode} bytes corrupted")

            offsets = [off for off, _, _ in records]
            # Stat fast path reads the full payload at offset 0 (followed by EOF
            # probe at offset == expected_len inside transfer()), never restarting at 0.
            self.assertEqual(
                offsets.count(0),
                1,
                f"{mode} must not restart reads from offset 0: {records}",
            )
            self.assertEqual(
                offsets,
                sorted(offsets),
                f"{mode} read offsets must be monotonic: {records}",
            )
            total_read = sum(ret for _, _, ret in records if ret > 0)
            self.assertEqual(total_read, expected_len, f"{mode} read extra bytes: {records}")

        # Over-limit blob rejected immediately from stat without any pread call.
        bools, _, strs, over_records = self._run_mode_traced("stat_over_limit")
        self.assertFalse(bools["ok"])
        self.assertIn("limit", strs["err"])
        self.assertEqual(over_records, [], f"over-limit stat should not pread: {over_records}")

    def test_chunked_fallback_advances_offset_and_never_restarts_at_zero(self) -> None:
        for mode, expected_len in (
            ("chunked_4k", 4096),
            ("chunked_4k_plus_1", 4097),
            ("chunked_large", 131072),
        ):
            bools, ints, _, records = self._run_mode_traced(mode)
            self.assertTrue(bools["ok"], f"{mode} failed")
            self.assertEqual(ints["len"], expected_len)
            self.assertTrue(bools["valid"], f"{mode} bytes corrupted")

            offsets = [off for off, _, _ in records]
            self.assertEqual(
                offsets.count(0),
                1,
                f"{mode} must never restart reads from offset 0: {records}",
            )
            self.assertEqual(
                offsets,
                sorted(offsets),
                f"{mode} read offsets must be strictly non-decreasing: {records}",
            )
            total_read = sum(ret for _, _, ret in records if ret > 0)
            self.assertEqual(total_read, expected_len, f"{mode} must read each byte once: {records}")

        bools, _, strs, over_records = self._run_mode_traced("chunked_over_limit")
        self.assertFalse(bools["ok"])
        self.assertIn("limit", strs["err"])
        over_offsets = [off for off, _, _ in over_records]
        self.assertEqual(over_offsets.count(0), 1, f"over-limit chunked restarted at 0: {over_records}")
        self.assertEqual(over_offsets, sorted(over_offsets))

        # Resuming from non-zero start_offset must only pread at offset >= start_offset.
        bools, ints, _, resume_records = self._run_mode_traced("chunked_resume_nonzero")
        self.assertTrue(bools["ok"], "chunked_resume_nonzero failed")
        self.assertEqual(ints["len"], 4097)
        self.assertTrue(bools["valid"], "chunked_resume_nonzero bytes corrupted")
        resume_offsets = [off for off, _, _ in resume_records]
        self.assertEqual(
            resume_offsets.count(0),
            0,
            f"chunked_resume_nonzero must never pread at offset 0: {resume_records}",
        )
        self.assertTrue(
            resume_offsets and all(off >= 1024 for off in resume_offsets),
            f"chunked_resume_nonzero must only pread at offset >= 1024: {resume_records}",
        )
        self.assertEqual(resume_offsets, sorted(resume_offsets))
        self.assertEqual(
            sum(ret for _, _, ret in resume_records if ret > 0),
            4097 - 1024,
            f"chunked_resume_nonzero must read only the remaining tail: {resume_records}",
        )


if __name__ == "__main__":
    unittest.main()
