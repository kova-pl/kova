"""Wave 4 Track M21-B: Cross-platform parity tests (macOS / Linux / Windows) for kova-thin & daemon primitives."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def _resolve_kova_core() -> Path:
    for key in ("KOVA_CORE_BIN", "KOVA_BIN"):
        val = os.environ.get(key, "")
        if val and Path(val).is_file():
            return Path(val).resolve()
    candidates = [
        ROOT / "build" / "kova",
        ROOT / "build" / "kova-stage3",
        Path("/Users/jihuayu/code/keel-wt-m17-int/build/kova-stage3"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    raise RuntimeError(f"kova core binary not found in {candidates}")


def _clean_env(cache_dir: Path, core_bin: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    core_parent = core_bin.parent
    source_root = core_parent.parent if (core_parent.parent / "std").is_dir() else ROOT
    env.update(
        KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
        KEEL_SOURCE_ROOT=str(source_root),
        KEEL_INSTALLED_ROOT=str(source_root),
        KEEL_STD_DIR=str(source_root / "std"),
        KOVA_STD_DIR=str(source_root / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        KOVA_CORE_BIN=str(core_bin),
    )
    if (core_parent / "keel_backend_libs.rsp").is_file():
        env["KEEL_BACKEND_RSP"] = str(core_parent / "keel_backend_libs.rsp")
    if (core_parent / "libkeel_rt.a").is_file():
        env["KEEL_RT_LIB"] = str(core_parent / "libkeel_rt.a")
    env.update(extra)
    return env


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


class M21CrossplatParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.core_bin = _resolve_kova_core()

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="m21-xplat-", dir="/tmp" if os.name != "nt" else None)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self._sockets: list[Path] = []
        self.addCleanup(self._stop_all_daemons)

    def _stop_all_daemons(self) -> None:
        thin_bin = ROOT / "build" / ("kova-thin.exe" if os.name == "nt" else "kova-thin")
        if not thin_bin.is_file():
            return
        for sock in self._sockets:
            if sock.exists():
                try:
                    subprocess.run(
                        [str(thin_bin), "daemon", "stop", "--socket", str(sock)],
                        cwd=self.root,
                        env=_clean_env(self.cache, self.core_bin),
                        capture_output=True,
                        timeout=10,
                    )
                except Exception:
                    pass

    def _assert_zero_llvm_linkage(self, binary: Path) -> None:
        if sys.platform == "darwin":
            out = subprocess.check_output(["otool", "-L", str(binary)], text=True)
            lines = [ln.strip() for ln in out.splitlines()[1:] if ln.strip()]
            self.assertTrue(lines, f"unexpected empty otool -L output: {out}")
            for ln in lines:
                self.assertNotIn("LLVM", ln, out)
                self.assertNotIn("lld", ln, out)
                self.assertNotIn("libc++", ln, out)
                self.assertNotIn("keel_rt", ln, out)
                self.assertTrue(ln.startswith("/usr/lib/libSystem."), f"unexpected dylib: {ln}")
        elif sys.platform.startswith("linux"):
            out = subprocess.check_output(["ldd", str(binary)], text=True)
            self.assertNotIn("libLLVM", out)
            self.assertNotIn("liblld", out)

    def test_build_thin_client_script_and_strict_c11_compile(self) -> None:
        if os.name == "nt":
            self.skipTest("bash build script check runs on POSIX hosts")
        out_bin = self.root / "kova-thin"
        subprocess.run(
            ["bash", str(ROOT / "scripts" / "build_thin_client.sh"), str(out_bin)],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertTrue(out_bin.is_file())
        self._assert_zero_llvm_linkage(out_bin)

        cc = os.environ.get("CC", "cc")
        direct_bin = self.root / "kova-thin-direct"
        subprocess.run(
            [
                cc,
                "-std=c11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-Wpedantic",
                str(ROOT / "runtime" / "native" / "kova_thin_client.c"),
                "-o",
                str(direct_bin),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self._assert_zero_llvm_linkage(direct_bin)

    def test_cmake_kova_thin_target_build_and_zero_llvm_linkage(self) -> None:
        cmake_text = (ROOT / "CMakeLists.txt").read_text(encoding="utf-8")
        self.assertIn("option(KOVA_BUILD_THIN_CLIENT", cmake_text)
        self.assertIn("add_executable(kova_thin runtime/native/kova_thin_client.c)", cmake_text)
        self.assertIn("OUTPUT_NAME kova-thin", cmake_text)

        build_dir = Path(os.environ.get("KOVA_BUILD_DIR", str(ROOT / "build")))
        if not (build_dir / "CMakeCache.txt").is_file():
            self.skipTest(f"configured CMake build directory not present at {build_dir}")

        subprocess.run(
            ["cmake", "--build", str(build_dir), "--target", "kova_thin"],
            check=True,
            capture_output=True,
            text=True,
        )
        cmake_bin = build_dir / ("kova-thin.exe" if os.name == "nt" else "kova-thin")
        self.assertTrue(cmake_bin.is_file(), f"missing CMake target output {cmake_bin}")
        self._assert_zero_llvm_linkage(cmake_bin)

    def test_windows_mingw_cross_compile_if_available(self) -> None:
        mingw = shutil.which("x86_64-w64-mingw32-gcc")
        if not mingw:
            self.skipTest("x86_64-w64-mingw32-gcc not installed on host")

        win_thin = self.root / "kova-thin.exe"
        subprocess.run(
            [
                mingw,
                "-std=c11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-Wpedantic",
                str(ROOT / "runtime" / "native" / "kova_thin_client.c"),
                "-lws2_32",
                "-o",
                str(win_thin),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertTrue(win_thin.is_file())

        win_pal_obj = self.root / "kova_pal_debug_os.obj"
        subprocess.run(
            [
                mingw,
                "-std=c11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-DWIN32_LEAN_AND_MEAN",
                "-DNOMINMAX",
                f"-I{ROOT / 'runtime' / 'abi' / 'include'}",
                "-c",
                str(ROOT / "runtime" / "native" / "kova_pal_debug_os.c"),
                "-o",
                str(win_pal_obj),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertTrue(win_pal_obj.is_file())

    def test_windows_and_linux_preprocessor_contracts(self) -> None:
        thin_src = (ROOT / "runtime" / "native" / "kova_thin_client.c").read_text(encoding="utf-8")
        pal_src = (ROOT / "runtime" / "native" / "kova_pal_debug_os.c").read_text(encoding="utf-8")
        hdr_src = (ROOT / "runtime" / "abi" / "include" / "keel" / "runtime" / "rt_host_os.h").read_text(
            encoding="utf-8"
        )

        _check_balanced_ifdefs(thin_src, "kova_thin_client.c")
        _check_balanced_ifdefs(pal_src, "kova_pal_debug_os.c")
        _check_balanced_ifdefs(hdr_src, "rt_host_os.h")

        # Windows parity contracts in kova_thin_client.c
        for token in (
            "#if defined(_WIN32)",
            "<winsock2.h>",
            "<afunix.h>",
            "SIO_AF_UNIX_GETPEERPID",
            "GetModuleFileNameA",
            "CreateProcessA",
            "DETACHED_PROCESS",
            "CREATE_NEW_PROCESS_GROUP",
            "GetFileAttributesExA",
            "_execv",
            "WSAPoll",
            "OpenProcessToken",
            "GetTokenInformation",
            "EqualSid",
        ):
            self.assertIn(token, thin_src, f"missing Windows token {token} in kova_thin_client.c")

        # Linux parity contracts in kova_thin_client.c
        for token in (
            "defined(__linux__)",
            "/proc/self/exe",
            "SO_PEERCRED",
            "struct ucred",
            "SOCK_CLOEXEC",
            "SOCK_NONBLOCK",
        ):
            self.assertIn(token, thin_src, f"missing Linux token {token} in kova_thin_client.c")

        # Windows + Linux parity contracts in kova_pal_debug_os.c
        for token in (
            "keel_rt_host_unix_listen",
            "keel_rt_host_unix_accept",
            "keel_rt_host_spawn_daemon",
            "keel_rt_host_rss_bytes",
            "keel_rt_host_stdio_capture_begin",
            "keel_rt_host_stdio_capture_end",
            "<afunix.h>",
            "SIO_AF_UNIX_GETPEERPID",
            "OpenProcessToken",
            "GetTokenInformation",
            "EqualSid",
            "PROCESS_MEMORY_COUNTERS",
            "GetProcessMemoryInfo",
            "DETACHED_PROCESS",
            "CREATE_NEW_PROCESS_GROUP",
            "_dup(",
            "_dup2(",
            "/proc/self/statm",
            "SO_PEERCRED",
            "setrlimit(RLIMIT_STACK",
        ):
            self.assertIn(token, pal_src, f"missing token {token} in kova_pal_debug_os.c")

        # Header declarations intact
        for decl in (
            "int keel_rt_host_unix_listen(const char *path);",
            "int keel_rt_host_unix_accept(int listen_fd, int64_t timeout_ms);",
            "int64_t keel_rt_host_spawn_daemon(const char *path, uintptr_t argv, uintptr_t envp);",
            "uint64_t keel_rt_host_rss_bytes(void);",
            "int keel_rt_host_stdio_capture_begin(int32_t state[4]);",
            "int keel_rt_host_stdio_capture_end(int32_t state[4], int64_t sizes[2]);",
        ):
            self.assertIn(decl, hdr_src, f"missing declaration {decl} in rt_host_os.h")

    @unittest.skipIf(os.name == "nt", "POSIX AF_UNIX end-to-end daemon test requires POSIX host")
    def test_end_to_end_cmake_thin_client_and_daemon(self) -> None:
        thin_bin = ROOT / "build" / "kova-thin"
        if not thin_bin.is_file():
            subprocess.run(["bash", str(ROOT / "scripts" / "build_thin_client.sh"), str(thin_bin)], check=True)

        sock = self.root / "m21-e2e.sock"
        self._sockets.append(sock)
        proj = self.root / "proj"
        (proj / "src").mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "m21_p", paths: ["src"] }\n', encoding="utf-8")
        (proj / "src" / "main.kova").write_text(
            'import std.io.{println}\nfn main() -> i64 {\n    println("m21-parity-ok")\n    return 5\n}\n',
            encoding="utf-8",
        )

        env = _clean_env(self.cache, self.core_bin, KOVA_DAEMON_SOCK=str(sock), KOVA_DAEMON_IDLE_SECS="30")
        # Auto-spawn + exec via thin client
        run_res = subprocess.run(
            [str(thin_bin), "run", str(proj)],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
            timeout=90,
        )
        self.assertEqual(run_res.returncode, 5, run_res.stdout + run_res.stderr)
        self.assertEqual(run_res.stdout, "m21-parity-ok\n")
        self.assertTrue(sock.exists())

        st = json.loads(
            subprocess.check_output(
                [str(thin_bin), "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root,
                env=env,
                text=True,
                timeout=15,
            )
        )
        self.assertTrue(st["running"])
        self.assertGreaterEqual(st["requests_served"], 1)

        # Strict mode check
        chk = subprocess.run(
            [str(thin_bin), "check", str(proj)],
            cwd=self.root,
            env=dict(env, KOVA_DAEMON_STRICT="1"),
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)

        # Stop cleanly
        stopped = json.loads(
            subprocess.check_output(
                [str(thin_bin), "daemon", "stop", "--socket", str(sock), "--json"],
                cwd=self.root,
                env=env,
                text=True,
                timeout=15,
            )
        )
        self.assertTrue(stopped["stopped"])
        self.assertFalse(sock.exists())


if __name__ == "__main__":
    unittest.main()
