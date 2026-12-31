"""Regression tests for obs audit partial writes, interruption, and rollback."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


HARNESS_SOURCE = r"""package kova_stage1

import stage1.obs_audit.{
    obs_audit_append_fd,
    obs_audit_write_all,
}
import rt.sys.mod.{HostOsKind, SysResult}
import rt.sys.posix.{dispatch_target_syscall6}
import std.bytes.{Bytes}
import std.mem.{ArenaMgr, ByteSize}
import std.process.{env_get}
import std.text.{parse_i64}

const TEST_ENOSPC: i32 = 28
const TEST_EINTR: i32 = 4

fn mock_single_shot(_os: HostOsKind, _arm64: bool, _fd: i32, _addr: usize, count: usize) -> SysResult {
    return SysResult { value: builtin.lossy_to[i64](count), errno: 0 }
}

fn mock_partial_chunks(_os: HostOsKind, _arm64: bool, _fd: i32, addr: usize, count: usize) -> SysResult {
    let offset = builtin.lossy_to[i64](addr)
    let rem = builtin.lossy_to[i64](count)
    if offset == 0 {
        return SysResult { value: 3, errno: 0 }
    }
    if offset == 3 {
        return SysResult { value: 4, errno: 0 }
    }
    return SysResult { value: rem, errno: 0 }
}

fn mock_scripted_partial_eintr(os: HostOsKind, arm64: bool, script_fd: i32, _addr: usize, count: usize) -> SysResult {
    let mut one = Bytes.try_with_capacity(1) catch {
        return SysResult { value: -1, errno: 5 }
    }
    defer one.drop()
    let read_nr: i64 = if os == HostOsKind.MacOs { 33554435 } else if arm64 { 63 } else { 0 }
    let r = dispatch_target_syscall6(
        os,
        arm64,
        read_nr,
        builtin.to[i64](script_fd),
        builtin.lossy_to[i64](builtin.addr(one.as_mut_ptr())),
        1,
        0,
        0,
        0,
    )
    if r.errno != 0 || r.value != 1 {
        return SysResult { value: -1, errno: 5 }
    }
    one.set_len(1)
    let op = builtin.to[i64](one.at(0) ?? { 0 })
    let rem = builtin.lossy_to[i64](count)
    if op == 80 { return SysResult { value: 3, errno: 0 } }
    if op == 73 { return SysResult { value: -1, errno: TEST_EINTR } }
    if op == 81 { return SysResult { value: 4, errno: 0 } }
    if op == 82 { return SysResult { value: rem, errno: 0 } }
    return SysResult { value: -1, errno: 5 }
}

fn mock_zero_write(_os: HostOsKind, _arm64: bool, _fd: i32, _addr: usize, _count: usize) -> SysResult {
    return SysResult { value: 0, errno: 0 }
}

fn mock_over_write(_os: HostOsKind, _arm64: bool, _fd: i32, _addr: usize, count: usize) -> SysResult {
    return SysResult { value: builtin.lossy_to[i64](count) + 1, errno: 0 }
}

fn mock_enospc_mid(_os: HostOsKind, _arm64: bool, _fd: i32, addr: usize, _count: usize) -> SysResult {
    if builtin.lossy_to[i64](addr) == 0 {
        return SysResult { value: 2, errno: 0 }
    }
    return SysResult { value: -1, errno: TEST_ENOSPC }
}

fn test_obs_audit_write_all() {
    assert_msg(obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_single_shot), "single-shot write")
    assert_msg(obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_partial_chunks), "multi-chunk partial write")
    assert_msg(obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 0, mock_zero_write), "zero-length write")
    assert_msg(!obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_zero_write), "zero write must fail")
    assert_msg(!obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_over_write), "over-remaining write must fail")
    assert_msg(!obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_enospc_mid), "ENOSPC mid-write must fail")

    let script_fd = parse_i64(env_get("W37_SCRIPT_FD") ?? { "-1" }) ?? { -1 }
    if script_fd >= 0 {
        assert_msg(
            obs_audit_write_all(
                HostOsKind.Linux,
                false,
                builtin.lossy_to[i32](script_fd),
                0,
                12,
                mock_scripted_partial_eintr,
            ),
            "scripted partial+EINTR interleaving must succeed",
        )
    }

    // Invalid fd / record checks for obs_audit_append_fd
    assert_msg(!obs_audit_append_fd(-1, 1, "ok\n"), "negative dir fd must fail")
    assert_msg(!obs_audit_append_fd(1, -1, "ok\n"), "negative file fd must fail")
    assert_msg(!obs_audit_append_fd(1, 1, "no-newline"), "record without trailing newline must fail")

    // End-to-end append + rollback on read-only fd when provided by host harness.
    let dir_fd = parse_i64(env_get("W37_AUDIT_DIR_FD") ?? { "-1" }) ?? { -1 }
    let rw_fd = parse_i64(env_get("W37_AUDIT_RW_FD") ?? { "-1" }) ?? { -1 }
    let ro_fd = parse_i64(env_get("W37_AUDIT_RO_FD") ?? { "-1" }) ?? { -1 }
    if dir_fd >= 0 && rw_fd >= 0 && ro_fd >= 0 {
        assert_msg(
            obs_audit_append_fd(builtin.lossy_to[i32](dir_fd), builtin.lossy_to[i32](rw_fd), "record_two\n"),
            "valid obs_audit_append_fd must succeed",
        )
        assert_msg(
            !obs_audit_append_fd(builtin.lossy_to[i32](dir_fd), builtin.lossy_to[i32](ro_fd), "must_fail\n"),
            "obs_audit_append_fd on read-only fd must fail and preserve boundary",
        )
    }
    println("OK:obs_audit")
}

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(4194304))
    defer arena.destroy()
    with (mem: arena) {
        test_obs_audit_write_all()
    }
    return 0
}
"""


class W37ObsAuditPurefixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not COMPILER.is_file():
            raise unittest.SkipTest(f"built kova binary is unavailable ({COMPILER})")
        cls._tmp = tempfile.TemporaryDirectory(prefix="kova-w37-purefix-")
        cls.work = Path(cls._tmp.name).resolve()
        cls.env = dict(
            os.environ,
            KOVA_INSTALLED_ROOT=str(ROOT),
            KOVA_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        )
        cls.env.pop("Z3_BIN", None)
        build_dir = COMPILER.parent
        link_args: list[str] = []
        for rsp in sorted(build_dir.glob("*_backend_libs.rsp")):
            cls.env["KOVA_BACKEND_RSP"] = str(rsp)
            for line in rsp.read_text(encoding="utf-8").splitlines():
                entry = line.strip()
                if entry:
                    link_args.append(f"--link-lib={entry}")
            break
        obs_stub = build_dir / "libkova_rt_obs_stub.a"
        if obs_stub.is_file():
            link_args.append(f"--link-lib={obs_stub}")

        src = cls.work / "w37_purefix_harness.kova"
        src.write_text(HARNESS_SOURCE, encoding="utf-8")
        cls.harness = cls.work / f"w37_purefix_harness{EXE}"
        build = subprocess.run(
            [str(COMPILER), "build", str(src), "-o", str(cls.harness), "-O0", *link_args],
            cwd=cls.work,
            env=cls.env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        if build.returncode != 0 or not cls.harness.is_file():
            raise AssertionError(
                f"Failed to build w37 harness:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}"
            )

        run_env = dict(cls.env)
        pass_fds: list[int] = []
        cls.audit_log = cls.work / "audit.log"
        cls.audit_ro = cls.work / "audit_ro.log"
        cls.script_file = cls.work / "write_script.txt"
        cls.audit_log.write_text("record_one\npartial_tail", encoding="utf-8")
        cls.audit_ro.write_text("stable_line\n", encoding="utf-8")
        cls.script_file.write_text("PIQIR", encoding="utf-8")
        opened_fds: list[int] = []
        try:
            if os.name != "nt":
                dir_fd = os.open(str(cls.work), os.O_RDONLY)
                rw_fd = os.open(str(cls.audit_log), os.O_RDWR)
                ro_fd = os.open(str(cls.audit_ro), os.O_RDONLY)
                script_fd = os.open(str(cls.script_file), os.O_RDONLY)
                opened_fds = [dir_fd, rw_fd, ro_fd, script_fd]
                pass_fds = opened_fds
                run_env["W37_AUDIT_DIR_FD"] = str(dir_fd)
                run_env["W37_AUDIT_RW_FD"] = str(rw_fd)
                run_env["W37_AUDIT_RO_FD"] = str(ro_fd)
                run_env["W37_SCRIPT_FD"] = str(script_fd)
            run = subprocess.run(
                [str(cls.harness)],
                cwd=cls.work,
                env=run_env,
                pass_fds=pass_fds,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if os.name != "nt":
                cls.script_pos = os.lseek(script_fd, 0, os.SEEK_CUR)
        finally:
            for fd in opened_fds:
                os.close(fd)
        if run.returncode != 0:
            raise AssertionError(
                f"w37 harness failed (rc={run.returncode}):\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}"
            )
        cls.harness_stdout = run.stdout

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_tmp"):
            cls._tmp.cleanup()

    def test_obs_audit_partial_write_interruption_and_rollback(self) -> None:
        self.assertIn("OK:obs_audit", self.harness_stdout)
        if os.name != "nt":
            # Verify all 5 scripted partial+EINTR steps (P, I, Q, I, R) were consumed.
            self.assertEqual(self.script_pos, 5)
            # Verify partial tail was truncated to boundary and record_two appended cleanly.
            self.assertEqual(self.audit_log.read_text(encoding="utf-8"), "record_one\nrecord_two\n")
            # Verify failed write on read-only fd preserved existing complete line intact.
            self.assertEqual(self.audit_ro.read_text(encoding="utf-8"), "stable_line\n")


if __name__ == "__main__":
    unittest.main()
