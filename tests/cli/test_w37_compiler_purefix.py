"""Regression tests for w37 compiler/daemon purefix (FINDING-3, 4, 5, 6)."""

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

import stage1.host_debug_format.{
    HddDiagnostic,
    HddSeverity,
    hdd_emit_diagnostics_json,
}
import stage1.host_resources_cli.{resources_quota_milli}
import stage1.obs_audit.{
    obs_audit_append_fd,
    obs_audit_arm64,
    obs_audit_os,
    obs_audit_write_all,
}
import stage1.runtime_abi.{
    buf_new,
    buf_push_byte,
    buf_push_str,
    build_buf_as_str,
}
import stage1.storage.vec.{DomainVec}
import rt.sys.mod.{HostOsKind, SysResult}
import rt.sys.posix.{PosixSyscallOp, dispatch_posix_syscall6}
import std.bytes.{Bytes}
import std.json.{JsonCursor}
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
    let r = dispatch_posix_syscall6(
        os,
        arm64,
        PosixSyscallOp.Read,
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

fn make_ctrl_text(prefix: String, b0: i64, b1: i64, suffix: String) -> String {
    let out = buf_new()
    buf_push_str(out, prefix)
    buf_push_byte(out, b0)
    buf_push_byte(out, b1)
    buf_push_str(out, suffix)
    return build_buf_as_str(out)
}

fn test_finding3_diagnostics_json() {
    let path = make_ctrl_text("p", 0, 27, ".kova")
    let msg = make_ctrl_text("m", 8, 12, "x")
    let hint = make_ctrl_text("h", 0, 27, "!")
    let diags = DomainVec[HddDiagnostic].new()
    defer diags.drop()
    diags.push(HddDiagnostic { code: "E0001", offset: 0, length: 1, message: msg, hint: hint })
    let emitted = hdd_emit_diagnostics_json(path, "a", diags)
    let expected = "{\n  \"file\": \"p\\u0000\\u001b.kova\",\n  \"error_count\": 1,\n  \"diagnostics\": [" +
        "\n    {\"code\": \"E0001\", \"severity\": \"error\", \"line\": 1, \"col\": 1, \"end_line\": 1, \"end_col\": 2," +
        " \"message\": \"m\\u0008\\u000cx\", \"hint\": \"h\\u0000\\u001b!\"}\n  ]\n}\n"
    assert_msg(emitted == expected, "RFC 8259 control escaping mismatch")
    let cursor = JsonCursor.create(emitted)
    assert_msg(cursor.skip_value().is_ok(), "diagnostics JSON failed to parse")
    assert_msg(cursor.expect_eof().is_ok(), "diagnostics JSON trailing data")

    let ovf = DomainVec[HddDiagnostic].new()
    defer ovf.drop()
    ovf.push(HddDiagnostic { code: "E0002", offset: 4294967295, length: 5, message: "max" })
    let emitted_ovf = hdd_emit_diagnostics_json("src.kova", "x", ovf)
    let expected_ovf = "{\n  \"file\": \"src.kova\",\n  \"error_count\": 1,\n  \"diagnostics\": [" +
        "\n    {\"code\": \"E0002\", \"severity\": \"error\", \"line\": 1, \"col\": 4294967296," +
        " \"end_line\": 1, \"end_col\": 4294967301, \"message\": \"max\"}\n  ]\n}\n"
    assert_msg(emitted_ovf == expected_ovf, "u32 max offset + length overflow mismatch")
    println("OK:finding3")
}

fn test_finding5_obs_audit_write_all() {
    assert_msg(obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_single_shot), "single-shot write")
    assert_msg(obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_partial_chunks), "multi-chunk partial write")
    assert_msg(!obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_zero_write), "zero write must fail")
    assert_msg(!obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_over_write), "over-remaining write must fail")
    assert_msg(!obs_audit_write_all(HostOsKind.Linux, false, 1, 0, 12, mock_enospc_mid), "ENOSPC mid-write must fail")

    let script_fd = parse_i64(env_get("W37_SCRIPT_FD") ?? { "-1" }) ?? { -1 }
    if script_fd >= 0 {
        let host_os = obs_audit_os()
        let host_arm64 = obs_audit_arm64()
        assert_msg(host_os != HostOsKind.Unknown, "host OS must be recognized for POSIX scripted test")
        assert_msg(
            obs_audit_write_all(
                host_os,
                host_arm64,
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
    println("OK:finding5")
}

fn test_finding6_resources_quota_milli() {
    assert_msg(resources_quota_milli(50000, 100000) == 500, "50000/100000 == 500")
    assert_msg(resources_quota_milli(1, 100000) == 1, "1/100000 == 1")
    assert_msg(resources_quota_milli(10000000000000000, 100000) == 100000000000000, "1e16/1e5 == 1e14")
    assert_msg(resources_quota_milli(9999999999999999, 10000000000000000) == 999, "(1e16-1)/1e16 == 999")
    assert_msg(resources_quota_milli(9223372036854776, 9223372036854777) == 999, "boundary clamp == 999")
    assert_msg(resources_quota_milli(9223372036854775807, 1) == 9223372036854775000, "i64::MAX / 1 saturation")
    assert_msg(resources_quota_milli(0, 100000) == -1, "cap == 0 unsupported")
    assert_msg(resources_quota_milli(-5, 100000) == -1, "cap < 0 unsupported")
    assert_msg(resources_quota_milli(50000, 0) == -1, "window == 0 unsupported")
    assert_msg(resources_quota_milli(50000, -10) == -1, "window < 0 unsupported")
    println("OK:finding6")
}

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(4194304))
    defer arena.destroy()
    with (mem: arena) {
        test_finding3_diagnostics_json()
        test_finding5_obs_audit_write_all()
        test_finding6_resources_quota_milli()
    }
    return 0
}
"""


class W37CompilerPurefixTests(unittest.TestCase):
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
                timeout=60,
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

    def test_finding3_5_6_runtime_harness(self) -> None:
        self.assertIn("OK:finding3", self.harness_stdout)
        self.assertIn("OK:finding5", self.harness_stdout)
        self.assertIn("OK:finding6", self.harness_stdout)
        if os.name != "nt":
            # Verify all 5 scripted partial+EINTR steps (P, I, Q, I, R) were consumed.
            self.assertEqual(self.script_pos, 5)
            # Verify partial tail was truncated to boundary and record_two appended cleanly.
            self.assertEqual(self.audit_log.read_text(encoding="utf-8"), "record_one\nrecord_two\n")
            # Verify failed write on read-only fd preserved existing complete line intact.
            self.assertEqual(self.audit_ro.read_text(encoding="utf-8"), "stable_line\n")

    def test_finding4_fmt_utf8_column_width_cli(self) -> None:
        cases = [
            (
                "cjk_short_single_line",
                'fn main() {\n    foo("中文测试字符串一二三四五六七八九十", "中文测试字符串一二三四五六七八九十")\n}\n',
                'fn main() {\n    foo("中文测试字符串一二三四五六七八九十", "中文测试字符串一二三四五六七八九十")\n}\n',
            ),
            (
                "emoji_short_single_line",
                'fn main() {\n    foo("🚀🎉🔥🌟🚀🎉🔥🌟🚀🎉🔥🌟🚀🎉", "🚀🎉🔥🌟🚀🎉🔥🌟🚀🎉🔥🌟🚀🎉")\n}\n',
                'fn main() {\n    foo("🚀🎉🔥🌟🚀🎉🔥🌟🚀🎉🔥🌟🚀🎉", "🚀🎉🔥🌟🚀🎉🔥🌟🚀🎉🔥🌟🚀🎉")\n}\n',
            ),
            (
                "cjk_long_wraps_with_trailing_comma",
                'fn main() {\n    foo("中文测试字符串一二三四五六七八九十中文测试字符串一二三四五六七八九十", "中文测试字符串一二三四五六七八九十中文测试字符串一二三四五六七八九十", "中文测试字符串一二三四五六七八九十")\n}\n',
                'fn main() {\n    foo(\n        "中文测试字符串一二三四五六七八九十中文测试字符串一二三四五六七八九十",\n        "中文测试字符串一二三四五六七八九十中文测试字符串一二三四五六七八九十",\n        "中文测试字符串一二三四五六七八九十",\n    )\n}\n',
            ),
            (
                "multiline_block_comment_cjk_tail",
                'fn main() {\n    /* header\n    中文测试字符串一二三四五六七八九十中文测试字符串一二三四五六七八九十 */ foo("a", "b")\n}\n',
                'fn main() {\n    /* header\n    中文测试字符串一二三四五六七八九十中文测试字符串一二三四五六七八九十 */\n    foo("a", "b")\n}\n',
            ),
        ]
        for name, src_text, expected in cases:
            with self.subTest(case=name):
                p = self.work / f"{name}.kova"
                p.write_text(src_text, encoding="utf-8")
                res = subprocess.run(
                    [str(COMPILER), "fmt", str(p)],
                    cwd=self.work,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                first = p.read_text(encoding="utf-8")
                self.assertEqual(first, expected)
                # Idempotency check: fmt(fmt(x)) == fmt(x)
                res2 = subprocess.run(
                    [str(COMPILER), "fmt", str(p)],
                    cwd=self.work,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
                self.assertEqual(p.read_text(encoding="utf-8"), expected)


if __name__ == "__main__":
    unittest.main()
