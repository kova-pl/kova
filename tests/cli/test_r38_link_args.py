"""Regression tests for linker rpath validation and symbol-tool path protection (R38 PR-06)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


HARNESS_SOURCE = r"""package kova_stage1

import stage1.llvm_lower_link.{lil_append_inputs, lil_symbol_tool_path, lil_release_sidecar_commands, lil_write_release_sidecar}
import stage1.storage.vec.{DomainVec}
import std.mem.{ArenaMgr, ByteSize}

fn join_args(args: DomainVec[String]) -> String {
    let mut out = ""
    let mut i = 0
    for arg in args {
        if i > 0 { out = out + "\t" }
        out = out + arg
        i += 1
    }
    return out
}

fn check_append(label: String, libraries: String, format: String) {
    let args = DomainVec[String].new()
    defer args.drop()
    match lil_append_inputs(args, libraries, format) {
        Ok(_) => { println("APPEND:" + label + "=OK:" + join_args(args)) },
        Err(e) => { println("APPEND:" + label + "=ERR:" + e) },
    }
}

fn check_tool_path(label: String, path: String) {
    println("PATH:" + label + "=" + lil_symbol_tool_path(path))
}

fn check_sidecar_cmds(label: String, os_name: String, executable: String) {
    let first = DomainVec[String].new()
    defer first.drop()
    let second = DomainVec[String].new()
    defer second.drop()
    match lil_release_sidecar_commands(os_name, executable, first, second) {
        Ok(suffix) => {
            println("SIDECAR:" + label + "=OK:" + suffix + "||" + join_args(first) + "||" + join_args(second))
        },
        Err(e) => {
            println("SIDECAR:" + label + "=ERR:" + e)
        },
    }
}

fn run_unit_cases() -> i64 {
    // Empty rpath tail must be rejected across all formats
    check_append("empty_rpath_macos", "-Wl,-rpath,", "macos")
    check_append("empty_rpath_darwin", "-Wl,-rpath,", "darwin")
    check_append("empty_rpath_linux", "-Wl,-rpath,", "linux")
    check_append("empty_rpath_wasm", "-Wl,-rpath,", "wasm")
    check_append("empty_rpath_empty_fmt", "-Wl,-rpath,", "")
    check_append("empty_rpath_crlf", "-Wl,-rpath,\r", "macos")
    check_append("empty_rpath_after_valid", "-lfoo\n-Wl,-rpath,\n-lbar", "linux")

    // Non-empty rpath conversion preserved for macOS and ELF
    check_append("macos_rpath", "-Wl,-rpath,/opt/lib", "macos")
    check_append("darwin_rpath", "-Wl,-rpath,@loader_path/../lib", "darwin")
    check_append("linux_rpath", "-Wl,-rpath,/opt/lib", "linux")
    check_append("linux_origin_rpath", "-Wl,-rpath,$ORIGIN/../lib", "linux")
    check_append("mixed_macos", "\n-lfoo\r\n-Wl,-rpath,/opt/a\n/tmp/libx.a\n-Wl,-rpath,@rpath/sub\n", "macos")
    check_append("mixed_linux", "\n-lfoo\r\n-Wl,-rpath,/opt/a\n/tmp/libx.a\n-Wl,-rpath,$ORIGIN/lib\n", "linux")

    // Symbol tool path normalization
    check_tool_path("leading_dash", "-foo")
    check_tool_path("leading_at", "@foo")
    check_tool_path("dot_slash_dash", "./-foo")
    check_tool_path("abs_dash", "/tmp/out/-foo")
    check_tool_path("abs_normal", "/tmp/out/app")
    check_tool_path("rel_subdir_dash", "dir/-foo")
    check_tool_path("rel_normal", "app")
    check_tool_path("double_dash_name", "--help")
    check_tool_path("single_dash", "-")

    // Mach-O release sidecar commands
    check_sidecar_cmds("macos_dash", "macos", "-foo")
    check_sidecar_cmds("macos_at", "macos", "@foo")
    check_sidecar_cmds("macos_dotslash_dash", "macos", "./-foo")
    check_sidecar_cmds("macos_abs_dash", "macos", "/tmp/out/-foo")
    check_sidecar_cmds("macos_abs_normal", "macos", "/tmp/out/app")
    check_sidecar_cmds("darwin_dash", "darwin", "-foo")

    // ELF release sidecar commands
    check_sidecar_cmds("linux_dash", "linux", "-foo")
    check_sidecar_cmds("linux_at", "linux", "@foo")
    check_sidecar_cmds("linux_dotslash_dash", "linux", "./-foo")
    check_sidecar_cmds("linux_abs_dash", "linux", "/tmp/out/-foo")
    check_sidecar_cmds("linux_abs_normal", "linux", "/tmp/out/app")

    // Error cases
    check_sidecar_cmds("empty_exec", "linux", "")
    check_sidecar_cmds("unsupported_os", "windows", "app.exe")

    return 0
}

fn run_sidecar_exec(executable: String) -> i64 {
    match lil_write_release_sidecar(executable) {
        Ok(_) => {
            println("EXEC_SIDECAR=OK")
            return 0
        },
        Err(e) => {
            println("EXEC_SIDECAR=ERR:" + e)
            return 1
        },
    }
}

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(4194304))
    defer arena.destroy()
    with (mem: arena) {
        let target = unsafe { keel_env_get("R38_SIDECAR_TARGET") }
        if target != "" {
            return run_sidecar_exec(target)
        }
        return run_unit_cases()
    }
}
"""


def _parse_unit_output(stdout: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    appends: dict[str, str] = {}
    paths: dict[str, str] = {}
    sidecars: dict[str, str] = {}
    for line in stdout.splitlines():
        if line.startswith("APPEND:"):
            key, val = line[len("APPEND:"):].split("=", 1)
            appends[key] = val
        elif line.startswith("PATH:"):
            key, val = line[len("PATH:"):].split("=", 1)
            paths[key] = val
        elif line.startswith("SIDECAR:"):
            key, val = line[len("SIDECAR:"):].split("=", 1)
            sidecars[key] = val
    return appends, paths, sidecars


class R38LinkArgsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not COMPILER.is_file():
            raise AssertionError(f"Set KOVA_BIN to a Stage-1 compiler ({COMPILER})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="kova-r38-link-args-")
        cls.build_root = Path(cls._build_dir.name).resolve()
        cls.build_env = dict(
            os.environ,
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        )
        build_dir = COMPILER.parent
        rsp = build_dir / "keel_backend_libs.rsp"
        link_args: list[str] = []
        if rsp.is_file():
            cls.build_env["KEEL_BACKEND_RSP"] = str(rsp)
            for line in rsp.read_text(encoding="utf-8").splitlines():
                entry = line.strip()
                if entry:
                    link_args.append(f"--link-lib={entry}")
        for candidate in (build_dir / "libkeel_rt_obs_stub.a", build_dir.parent / "lib" / "libkeel_rt_obs_stub.a"):
            if candidate.is_file():
                link_args.append(f"--link-lib={candidate}")
                break

        src = cls.build_root / "r38_link_args_harness.kova"
        src.write_text(HARNESS_SOURCE, encoding="utf-8")
        cls.harness = cls.build_root / f"r38_link_args_harness{EXE}"
        result = subprocess.run(
            [str(COMPILER), "build", str(src), "-o", str(cls.harness), "-O0", *link_args],
            cwd=cls.build_root,
            env=cls.build_env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        if result.returncode != 0 or not cls.harness.is_file():
            raise AssertionError(
                f"Failed to build R38 link args harness:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        run = subprocess.run(
            [str(cls.harness)],
            cwd=cls.build_root,
            env=cls.build_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"R38 link args harness failed (rc={run.returncode}):\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}"
            )
        cls.appends, cls.paths, cls.sidecars = _parse_unit_output(run.stdout)

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_build_dir"):
            cls._build_dir.cleanup()

    def test_empty_rpath_rejected(self) -> None:
        for key in (
            "empty_rpath_macos",
            "empty_rpath_darwin",
            "empty_rpath_linux",
            "empty_rpath_wasm",
            "empty_rpath_empty_fmt",
            "empty_rpath_crlf",
            "empty_rpath_after_valid",
        ):
            val = self.appends.get(key, "")
            self.assertTrue(val.startswith("ERR:"), f"expected error for {key}, got {val!r}")
            self.assertIn("rpath", val.lower(), f"expected rpath diagnostic for {key}, got {val!r}")

    def test_non_empty_rpath_conversion_preserved(self) -> None:
        expected = {
            "macos_rpath": "OK:-rpath\t/opt/lib",
            "darwin_rpath": "OK:-rpath\t@loader_path/../lib",
            "linux_rpath": "OK:--rpath=/opt/lib",
            "linux_origin_rpath": "OK:--rpath=$ORIGIN/../lib",
            "mixed_macos": "OK:-lfoo\t-rpath\t/opt/a\t/tmp/libx.a\t-rpath\t@rpath/sub",
            "mixed_linux": "OK:-lfoo\t--rpath=/opt/a\t/tmp/libx.a\t--rpath=$ORIGIN/lib",
        }
        for key, want in expected.items():
            got = self.appends.get(key)
            self.assertEqual(got, want, f"rpath conversion mismatch for {key}")
            # Invariant: never pass empty arguments to lil_arguments
            parts = got[len("OK:"):].split("\t")
            self.assertTrue(all(p != "" for p in parts), f"empty arg found in {key}: {parts!r}")

    def test_symbol_tool_path_normalization(self) -> None:
        expected = {
            "leading_dash": "./-foo",
            "leading_at": "./@foo",
            "dot_slash_dash": "./-foo",
            "abs_dash": "/tmp/out/-foo",
            "abs_normal": "/tmp/out/app",
            "rel_subdir_dash": "dir/-foo",
            "rel_normal": "app",
            "double_dash_name": "./--help",
            "single_dash": "./-",
        }
        for key, want in expected.items():
            self.assertEqual(self.paths.get(key), want, f"path normalization mismatch for {key}")

    def test_macos_sidecar_commands_protect_paths_and_keep_naming(self) -> None:
        expected = {
            "macos_dash": "OK:.dSYM||-o\t./-foo.dSYM\t./-foo||-S\t-\t./-foo",
            "macos_at": "OK:.dSYM||-o\t./@foo.dSYM\t./@foo||-S\t-\t./@foo",
            "macos_dotslash_dash": "OK:.dSYM||-o\t./-foo.dSYM\t./-foo||-S\t-\t./-foo",
            "macos_abs_dash": "OK:.dSYM||-o\t/tmp/out/-foo.dSYM\t/tmp/out/-foo||-S\t-\t/tmp/out/-foo",
            "macos_abs_normal": "OK:.dSYM||-o\t/tmp/out/app.dSYM\t/tmp/out/app||-S\t-\t/tmp/out/app",
            "darwin_dash": "OK:.dSYM||-o\t./-foo.dSYM\t./-foo||-S\t-\t./-foo",
        }
        for key, want in expected.items():
            self.assertEqual(self.sidecars.get(key), want, f"macOS sidecar command mismatch for {key}")

    def test_linux_sidecar_commands_protect_paths_and_keep_naming(self) -> None:
        expected = {
            "linux_dash": "OK:.debug||--only-keep-debug\t--\t./-foo\t./-foo.debug||--strip-debug\t--add-gnu-debuglink=./-foo.debug\t--\t./-foo",
            "linux_at": "OK:.debug||--only-keep-debug\t--\t./@foo\t./@foo.debug||--strip-debug\t--add-gnu-debuglink=./@foo.debug\t--\t./@foo",
            "linux_dotslash_dash": "OK:.debug||--only-keep-debug\t--\t./-foo\t./-foo.debug||--strip-debug\t--add-gnu-debuglink=./-foo.debug\t--\t./-foo",
            "linux_abs_dash": "OK:.debug||--only-keep-debug\t--\t/tmp/out/-foo\t/tmp/out/-foo.debug||--strip-debug\t--add-gnu-debuglink=/tmp/out/-foo.debug\t--\t/tmp/out/-foo",
            "linux_abs_normal": "OK:.debug||--only-keep-debug\t--\t/tmp/out/app\t/tmp/out/app.debug||--strip-debug\t--add-gnu-debuglink=/tmp/out/app.debug\t--\t/tmp/out/app",
        }
        for key, want in expected.items():
            self.assertEqual(self.sidecars.get(key), want, f"Linux sidecar command mismatch for {key}")

    def test_sidecar_command_errors(self) -> None:
        self.assertTrue(self.sidecars.get("empty_exec", "").startswith("ERR:"))
        self.assertTrue(self.sidecars.get("unsupported_os", "").startswith("ERR:"))

    def test_sidecar_exec_passes_safe_argv_without_shell(self) -> None:
        if sys.platform not in ("linux", "darwin"):
            self.skipTest("release sidecar execution requires Linux or macOS")
        with tempfile.TemporaryDirectory(prefix="kova-r38-sidecar-mock-") as td:
            work = Path(td).resolve()
            tools_dir = work / "tools"
            tools_dir.mkdir()
            log_file = work / "invocations.jsonl"
            mock_script = (
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                f"with open({str(log_file)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'tool': os.path.basename(sys.argv[0]), 'argv': sys.argv[1:]}) + '\\n')\n"
            )
            tool_names = ("llvm-objcopy",) if sys.platform == "linux" else ("dsymutil", "llvm-strip")
            for name in tool_names:
                tool_path = tools_dir / name
                tool_path.write_text(mock_script, encoding="utf-8")
                tool_path.chmod(tool_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            env = dict(self.build_env, KEEL_LLVM_TOOLS_DIR=str(tools_dir))
            abs_target = str(work / "-abs-out")
            cases = [
                ("-foo", "./-foo"),
                ("@foo", "./@foo"),
                ("./-foo", "./-foo"),
                (abs_target, abs_target),
            ]
            for raw_target, safe_target in cases:
                log_file.write_text("", encoding="utf-8")
                res = subprocess.run(
                    [str(self.harness)],
                    cwd=work,
                    env=dict(env, R38_SIDECAR_TARGET=raw_target),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 0, f"sidecar exec failed for {raw_target}: {res.stdout}\n{res.stderr}")
                records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(records), 2, f"expected 2 tool invocations for {raw_target}, got {records}")
                if sys.platform == "linux":
                    self.assertEqual(
                        records[0]["argv"],
                        ["--only-keep-debug", "--", safe_target, f"{safe_target}.debug"],
                    )
                    self.assertEqual(
                        records[1]["argv"],
                        ["--strip-debug", f"--add-gnu-debuglink={safe_target}.debug", "--", safe_target],
                    )
                else:
                    self.assertEqual(
                        records[0]["argv"],
                        ["-o", f"{safe_target}.dSYM", safe_target],
                    )
                    self.assertEqual(
                        records[1]["argv"],
                        ["-S", "-", safe_target],
                    )

    def test_macos_sidecar_exec_uses_strip_fallback(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("Apple strip fallback test runs on macOS")
        with tempfile.TemporaryDirectory(prefix="kova-r38-strip-fallback-") as td:
            work = Path(td).resolve()
            tools_dir = work / "tools"
            tools_dir.mkdir()
            log_file = work / "invocations.jsonl"
            mock_script = (
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                f"with open({str(log_file)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'tool': os.path.basename(sys.argv[0]), 'argv': sys.argv[1:]}) + '\\n')\n"
            )
            for name in ("dsymutil", "strip"):
                tool_path = tools_dir / name
                tool_path.write_text(mock_script, encoding="utf-8")
                tool_path.chmod(tool_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            result = subprocess.run(
                [str(self.harness)],
                cwd=work,
                env=dict(self.build_env, KEEL_LLVM_TOOLS_DIR=str(tools_dir), R38_SIDECAR_TARGET="@foo"),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, f"strip fallback failed: {result.stdout}\n{result.stderr}")
            records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual([record["tool"] for record in records], ["dsymutil", "strip"])
            self.assertEqual(records[1]["argv"], ["-S", "-", "./@foo"])

    def test_real_elf_sidecar_with_leading_dash_names(self) -> None:
        if sys.platform != "linux":
            self.skipTest("real ELF objcopy test runs on Linux")
        if not (shutil.which("llvm-objcopy") or shutil.which("objcopy")):
            self.skipTest("requires objcopy or llvm-objcopy")
        with tempfile.TemporaryDirectory(prefix="kova-r38-sidecar-real-") as td:
            work = Path(td).resolve()
            targets = [
                ("-foo", work / "-foo", work / "-foo.debug"),
                ("@foo", work / "@foo", work / "@foo.debug"),
                ("./-bar", work / "-bar", work / "-bar.debug"),
                (str(work / "-abs-baz"), work / "-abs-baz", work / "-abs-baz.debug"),
            ]
            for cli_arg, exe_path, sidecar_path in targets:
                shutil.copy2(self.harness, exe_path)
                res = subprocess.run(
                    [str(self.harness)],
                    cwd=work,
                    env=dict(self.build_env, R38_SIDECAR_TARGET=cli_arg),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 0, f"real objcopy failed for {cli_arg}: {res.stdout}\n{res.stderr}")
                self.assertTrue(sidecar_path.is_file(), f"expected sidecar {sidecar_path} to exist")
                self.assertGreater(sidecar_path.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
