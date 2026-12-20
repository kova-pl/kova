"""Targeted tests for Debug dynamic libkeel_rt.dylib linking and -dead_strip omission."""

from __future__ import annotations

import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SAMPLE_SOURCE = """package main
import std.io.{println}
import std.crypto.{sha256_hex}

pub fn dead_sentinel_fn() -> i64 {
    return 12345
}

fn main() {
    println("dbg:" + sha256_hex("hello"))
}
"""
EXPECTED_OUT = "dbg:2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"


def _raise_stack_limit() -> None:
    if sys.platform != "darwin":
        return
    stack = 32 * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    if 0 < soft < stack and (hard == resource.RLIM_INFINITY or hard >= stack):
        resource.setrlimit(resource.RLIMIT_STACK, (stack, hard))


def _resolve_compiler_and_dylib() -> tuple[Path | None, Path | None]:
    candidates: list[Path] = []
    if os.environ.get("KOVA_BIN"):
        candidates.append(Path(os.environ["KOVA_BIN"]).resolve())
    if os.environ.get("KOVA_BUILD_DIR"):
        candidates.append(Path(os.environ["KOVA_BUILD_DIR"]).resolve() / "kova")
    for rel in ("build-cmake/kova", "build/kova"):
        candidates.append(ROOT / rel)
    for exe in candidates:
        if exe.is_file():
            dylib = exe.parent / "libkeel_rt.dylib"
            if dylib.is_file():
                return exe, dylib
    return None, None


@unittest.skipUnless(sys.platform == "darwin", "libkeel_rt.dylib is macOS-only")
class DebugDylibLinkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _raise_stack_limit()
        cls.compiler, cls.dylib = _resolve_compiler_and_dylib()
        if cls.compiler is None or cls.dylib is None:
            raise unittest.SkipTest("kova binary with sibling libkeel_rt.dylib not found")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-debug-dylib-")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()

    def _base_env(self, **overrides: str) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "KEEL_RT_LIB",
            "KEEL_RT_DYLIB",
            "KEEL_DEBUG_STATIC_RT",
            "KEEL_BACKEND_RSP",
            "KEEL_GLOBAL_CACHE_DIR",
            "KEEL_LOCAL_CACHE_DIR",
            "KEEL_BRIDGE_WORKER_CACHE_DIR",
        ):
            env.pop(key, None)
        env["KEEL_SOURCE_ROOT"] = str(ROOT)
        env["KEEL_INSTALLED_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KEEL_STD_DIR"] = str(ROOT / "std")
        env["KEEL_GLOBAL_CACHE_DIR"] = str(self.work / "global-cache")
        env["KEEL_LOCAL_CACHE_DIR"] = str(self.work / "local-cache")
        env["KEEL_BRIDGE_WORKER_CACHE_DIR"] = str(self.work / "bridge-cache")
        env.update(overrides)
        return env

    def _run(self, argv: list[str | Path], env: dict[str, str] | None = None) -> str:
        proc = subprocess.run(
            [str(a) for a in argv],
            cwd=self.work,
            env=env,
            text=True,
            capture_output=True,
            timeout=180,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"command failed ({proc.returncode}): {argv}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        return proc.stdout

    def _otool_libs(self, binary: Path) -> str:
        return self._run(["otool", "-L", binary])

    def _otool_load(self, binary: Path) -> str:
        return self._run(["otool", "-l", binary])

    def _nm_symbols(self, binary: Path) -> str:
        return self._run(["nm", binary])

    def test_dylib_install_name(self):
        out = self._run(["otool", "-D", self.dylib]).strip().splitlines()
        self.assertEqual(out[-1].strip(), "@rpath/libkeel_rt.dylib")

    def test_debug_links_dylib_without_dead_strip_and_runs(self):
        src = self.work / "app.kova"
        src.write_text(SAMPLE_SOURCE, encoding="utf-8")
        exe = self.work / "app-debug"
        env = self._base_env()
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)

        libs = self._otool_libs(exe)
        self.assertIn("@rpath/libkeel_rt.dylib", libs)
        load_cmds = self._otool_load(exe)
        self.assertIn(str(self.dylib.parent.resolve()), load_cmds)
        self.assertIn("dead_sentinel_fn", self._nm_symbols(exe))
        self.assertEqual(self._run([exe], env=env).strip(), EXPECTED_OUT)

    def test_debug_static_rt_override_uses_static_and_dead_strip(self):
        src = self.work / "app.kova"
        src.write_text(SAMPLE_SOURCE, encoding="utf-8")
        exe = self.work / "app-debug-static"
        env = self._base_env(KEEL_DEBUG_STATIC_RT="1")
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)

        self.assertNotIn("libkeel_rt.dylib", self._otool_libs(exe))
        self.assertNotIn("dead_sentinel_fn", self._nm_symbols(exe))
        self.assertEqual(self._run([exe], env=env).strip(), EXPECTED_OUT)

    def test_release_remains_static_with_dead_strip(self):
        src = self.work / "app.kova"
        src.write_text(SAMPLE_SOURCE, encoding="utf-8")
        exe = self.work / "app-release"
        env = self._base_env()
        self._run([self.compiler, "build", src, "--release", "-o", exe], env=env)

        self.assertNotIn("libkeel_rt.dylib", self._otool_libs(exe))
        self.assertNotIn("dead_sentinel_fn", self._nm_symbols(exe))
        self.assertEqual(self._run([exe], env=env).strip(), EXPECTED_OUT)

    def test_debug_falls_back_to_static_when_dylib_absent_and_respects_override(self):
        isolated_root = self.work / "isolated-sdk"
        isolated_bin = isolated_root / "bin"
        isolated_lib = isolated_root / "lib"
        isolated_bin.mkdir(parents=True)
        isolated_lib.mkdir(parents=True)
        for tree in ("std", "core", "runtime"):
            shutil.copytree(ROOT / tree, isolated_root / tree)
        compiler_copy = isolated_bin / "kova"
        shutil.copy2(self.compiler, compiler_copy)
        for name in ("libkeel_rt.a", "libkova_rt_core.a", "libkeel_crypto_rt.a"):
            src_lib = self.compiler.parent / name
            if src_lib.is_file():
                shutil.copy2(src_lib, isolated_lib / name)

        src = self.work / "app.kova"
        src.write_text(SAMPLE_SOURCE, encoding="utf-8")

        exe_static = self.work / "app-fallback"
        env_fallback = self._base_env(
            KEEL_INSTALLED_ROOT=str(isolated_root),
            KEEL_SOURCE_ROOT=str(isolated_root),
            KOVA_STD_DIR=str(isolated_root / "std"),
            KEEL_STD_DIR=str(isolated_root / "std"),
            KEEL_RT_LIB=str(isolated_lib / "libkeel_rt.a"),
        )
        self._run([compiler_copy, "build", src, "--opt=0", "-o", exe_static], env=env_fallback)
        self.assertNotIn("libkeel_rt.dylib", self._otool_libs(exe_static))
        self.assertIn("dead_sentinel_fn", self._nm_symbols(exe_static))
        self.assertEqual(self._run([exe_static], env=env_fallback).strip(), EXPECTED_OUT)

        exe_override = self.work / "app-override"
        env_override = dict(env_fallback, KEEL_RT_DYLIB=str(self.dylib))
        self._run([compiler_copy, "build", src, "--opt=0", "-o", exe_override], env=env_override)
        self.assertIn("@rpath/libkeel_rt.dylib", self._otool_libs(exe_override))
        self.assertIn("dead_sentinel_fn", self._nm_symbols(exe_override))
        self.assertEqual(self._run([exe_override], env=env_override).strip(), EXPECTED_OUT)

    def test_debug_link_cache_and_incremental_rebuild(self):
        src = self.work / "inc.kova"
        src.write_text(
            'package main\nimport std.io.{println}\nfn main() { println("v1") }\n',
            encoding="utf-8",
        )
        exe = self.work / "app-inc"
        env = self._base_env()

        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)
        self.assertIn("@rpath/libkeel_rt.dylib", self._otool_libs(exe))
        self.assertEqual(self._run([exe], env=env).strip(), "v1")

        # No-op rebuild hits link/noop cache while keeping dynamic linkage.
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)
        self.assertIn("@rpath/libkeel_rt.dylib", self._otool_libs(exe))
        self.assertEqual(self._run([exe], env=env).strip(), "v1")

        # Source edit relinks dynamically against libkeel_rt.dylib.
        src.write_text(
            'package main\nimport std.io.{println}\nfn main() { println("v2") }\n',
            encoding="utf-8",
        )
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)
        self.assertIn("@rpath/libkeel_rt.dylib", self._otool_libs(exe))
        self.assertEqual(self._run([exe], env=env).strip(), "v2")

    def test_debug_dylib_noop_skips_cas_copy_and_invalidates_on_dylib_change(self):
        proj = self.work / "proj"
        (proj / "src").mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "fastpath", version: "0.1.0", paths: ["src", "mod.kova"] }\n', encoding="utf-8")
        src = proj / "src" / "main.kova"
        src.write_text("package fastpath\n" + SAMPLE_SOURCE.replace("package main\n", ""), encoding="utf-8")
        exe = proj / "app-fastpath"
        rt_dir = self.work / "rt"
        rt_dir.mkdir()
        dylib_copy = rt_dir / "libkeel_rt.dylib"
        shutil.copy2(self.dylib, dylib_copy)
        env = self._base_env(KEEL_RT_DYLIB=str(dylib_copy))

        first = json.loads(
            self._run([self.compiler, "build", proj, "--opt=0", "-o", exe, "--timings", "--format=json"], env=env)
            .splitlines()[-1]
        )
        self.assertFalse(first.get("noop_fastpath"))
        self.assertEqual(self._run([exe], env=env).strip(), EXPECTED_OUT)

        global_cache = Path(env["KEEL_GLOBAL_CACHE_DIR"])
        self.assertEqual(list((global_cache / "link-actions-v2").glob("*/*")), [])
        exe_bytes = exe.read_bytes()
        self.assertFalse(
            any(p.is_file() and p.read_bytes() == exe_bytes for p in (global_cache / "cas").glob("??/*"))
        )

        # Unchanged rebuild must hit noop fastpath.
        noop = json.loads(
            self._run([self.compiler, "build", proj, "--opt=0", "-o", exe, "--timings", "--format=json"], env=env)
            .splitlines()[-1]
        )
        self.assertTrue(noop.get("noop_fastpath"))
        self.assertFalse(noop.get("noop_restored"))

        # Replacing libkeel_rt.dylib (even preserving size & mtime) must invalidate noop.
        stat = dylib_copy.stat()
        replacement = rt_dir / "libkeel_rt_replacement.dylib"
        shutil.copy2(dylib_copy, replacement)
        data = bytearray(replacement.read_bytes())
        data[-1] ^= 0x01
        replacement.write_bytes(data)
        replacement.replace(dylib_copy)
        os.utime(dylib_copy, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        invalidated = json.loads(
            self._run([self.compiler, "build", proj, "--opt=0", "-o", exe, "--timings", "--format=json"], env=env)
            .splitlines()[-1]
        )
        self.assertFalse(invalidated.get("noop_fastpath"))

        # Deleting output cleanly misses noop & relinks dynamically.
        exe.unlink()
        rebuilt = json.loads(
            self._run([self.compiler, "build", proj, "--opt=0", "-o", exe, "--timings", "--format=json"], env=env)
            .splitlines()[-1]
        )
        self.assertFalse(rebuilt.get("noop_fastpath"))
        self.assertIn("@rpath/libkeel_rt.dylib", self._otool_libs(exe))

        # Static RT and Release continue publishing executable blobs to CAS.
        exe_static = proj / "app-static-cas"
        self._run([self.compiler, "build", proj, "--opt=0", "-o", exe_static], env=self._base_env(KEEL_DEBUG_STATIC_RT="1"))
        self.assertTrue(list((global_cache / "link-actions-v2").glob("*/*")))


if __name__ == "__main__":
    unittest.main()
