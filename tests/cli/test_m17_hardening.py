"""Track D (M17): Toolchain production hardening tests.

Covers:
1. 8 MiB default stack (ulimit -Ss 8192) self-check & multi-CGU worker execution.
2. keel_rt_host_rss_bytes() > 0 & daemon RSS watermark configuration.
3. Default CAS/cache LRU byte-quota pruning (preserving sockets/locks/generations).
4. Debug libkeel_rt.dylib Mach-O ABI-hash binding, link-cache invalidation, and
   runtime ABI mismatch rejection.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import resource
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def _resolve_compiler() -> Path:
    candidates: list[Path] = []
    if os.environ.get("KOVA_BIN"):
        candidates.append(Path(os.environ["KOVA_BIN"]).resolve())
    if os.environ.get("KOVA_BUILD_DIR"):
        candidates.append(Path(os.environ["KOVA_BUILD_DIR"]).resolve() / "kova")
    for rel in ("build/kova", "build-cmake/kova"):
        candidates.append(ROOT / rel)
    for exe in candidates:
        if exe.is_file():
            return exe
    raise RuntimeError(f"kova compiler binary not found in {candidates}")


def _patch_macho_uuid_and_resign(dylib: Path) -> None:
    """Flip one byte in LC_UUID of a 64-bit Mach-O dylib and ad-hoc re-sign."""
    data = bytearray(dylib.read_bytes())
    magic, _, _, _, ncmds, sizeofcmds, _, _ = struct.unpack_from("<IIIIIIII", data, 0)
    if magic != 0xFEEDFACF:
        raise AssertionError(f"unexpected Mach-O magic {magic:#x}")
    pos = 32
    end = 32 + sizeofcmds
    patched = False
    for _ in range(ncmds):
        if pos + 8 > end:
            break
        cmd, cmdsize = struct.unpack_from("<II", data, pos)
        if cmd == 0x1B and cmdsize >= 24:  # LC_UUID
            data[pos + 8] ^= 0x5A
            patched = True
            break
        pos += cmdsize
    if not patched:
        raise AssertionError("LC_UUID load command not found in dylib")
    dylib.write_bytes(data)
    subprocess.run(["codesign", "-f", "-s", "-", str(dylib)], check=True, capture_output=True)


class M17HardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.compiler = _resolve_compiler()
        cls.dylib = cls.compiler.parent / "libkeel_rt.dylib"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="kova-m17-hardening-")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()

    def _base_env(self, **overrides: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
        env.update(
            KEEL_SOURCE_ROOT=str(ROOT),
            KEEL_INSTALLED_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KEEL_STD_DIR=str(ROOT / "std"),
            KEEL_GLOBAL_CACHE_DIR=str(self.work / "global-cache"),
            KEEL_LOCAL_CACHE_DIR=str(self.work / "local-cache"),
            KEEL_BRIDGE_WORKER_CACHE_DIR=str(self.work / "bridge-cache"),
        )
        backend_rsp = self.compiler.parent / "keel_backend_libs.rsp"
        if backend_rsp.is_file():
            env["KEEL_BACKEND_RSP"] = str(backend_rsp)
        env.update(overrides)
        return env

    def _run(
        self,
        argv: list[str | Path],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        stack_limit_bytes: int | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        def _preexec() -> None:
            if stack_limit_bytes is not None:
                _, hard = resource.getrlimit(resource.RLIMIT_STACK)
                target = stack_limit_bytes
                if hard != resource.RLIM_INFINITY and target > hard:
                    target = hard
                resource.setrlimit(resource.RLIMIT_STACK, (target, hard))

        proc = subprocess.run(
            [str(a) for a in argv],
            cwd=cwd or self.work,
            env=env,
            text=True,
            capture_output=True,
            timeout=180,
            preexec_fn=_preexec if (stack_limit_bytes is not None and os.name != "nt") else None,
        )
        if check:
            self.assertEqual(
                proc.returncode,
                0,
                f"command failed ({proc.returncode}): {argv}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )
        return proc

    def test_default_8mb_stack_self_check_and_workers(self) -> None:
        if sys.platform == "darwin":
            otool = self._run(["otool", "-l", self.compiler]).stdout
            match = re.search(r"cmd LC_MAIN.*?stacksize (\d+)", otool, re.S)
            self.assertIsNotNone(match, otool)
            self.assertGreaterEqual(int(match.group(1)), 32 * 1024 * 1024)

        stack_8mb = 8 * 1024 * 1024
        self._run(
            [self.compiler, "check", ROOT / "compiler" / "kova_s1.kova"],
            cwd=ROOT,
            env=self._base_env(KEEL_CGU_JOBS="4"),
            stack_limit_bytes=stack_8mb,
        )

    def test_host_rss_bytes_and_abi_fingerprint_runtime(self) -> None:
        src = self.work / "rss_check.kova"
        src.write_text(
            """package main
import std.io.{println}

extern "C" fn keel_rt_host_rss_bytes() -> u64
extern "C" fn keel_rt_abi_fingerprint() -> String

fn main() {
    let rss = unsafe { keel_rt_host_rss_bytes() }
    let fp = unsafe { keel_rt_abi_fingerprint() }
    println(f"rss={rss}")
    println(f"fp={fp}")
}
""",
            encoding="utf-8",
        )
        exe = self.work / "rss_check"
        env = self._base_env()
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)
        out = self._run([exe], env=env).stdout
        rss_match = re.search(r"rss=(\d+)", out)
        fp_match = re.search(r"fp=([0-9a-fA-F]+|keel-rt-abi-v1)", out)
        self.assertIsNotNone(rss_match, out)
        self.assertIsNotNone(fp_match, out)
        self.assertGreater(int(rss_match.group(1)), 0)
        if sys.platform == "darwin":
            self.assertEqual(len(fp_match.group(1)), 32)

    def test_cache_lru_pruning_enforces_quota_and_preserves_protected_files(self) -> None:
        cache_dir = self.work / "lru-cache"
        old_blob_dir = cache_dir / "cas" / "aa"
        new_blob_dir = cache_dir / "cas" / "bb"
        ac_dir = cache_dir / "ac" / "cc"
        daemon_dir = cache_dir / "daemon"
        locks_dir = cache_dir / "locks"
        gen_dir = cache_dir / "cas" / "v2" / "generations"
        for d in (old_blob_dir, new_blob_dir, ac_dir, daemon_dir, locks_dir, gen_dir):
            d.mkdir(parents=True, exist_ok=True)

        oldest = old_blob_dir / ("a" * 64)
        older_ac = ac_dir / ("c" * 64)
        newer = new_blob_dir / ("b" * 64)
        oldest.write_bytes(b"x" * 600_000)
        older_ac.write_bytes(b"y" * 250_000)
        newer.write_bytes(b"z" * 100_000)

        now = 1_700_000_000
        os.utime(oldest, (now - 3000, now - 3000))
        os.utime(older_ac, (now - 2000, now - 2000))
        os.utime(newer, (now - 100, now - 100))

        # Protected files that MUST NEVER be deleted by LRU pruning.
        sock_placeholder = daemon_dir / "kova-0123456789abcdef.sock"
        lock_file = locks_dir / "active.lock"
        root_lock = cache_dir / "gc.lock"
        gen_pin = gen_dir / "gen1"
        for p in (sock_placeholder, lock_file, root_lock, gen_pin):
            p.write_text("keep\n", encoding="utf-8")

        src = self.work / "hello.kova"
        src.write_text('package main\nimport std.io.{println}\nfn main() { println("ok") }\n', encoding="utf-8")
        exe = self.work / "hello"
        env = self._base_env(
            KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
            KEEL_NOOP_FASTPATH="0",
            KEEL_DEBUG_STATIC_RT="1",
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
            KOVA_CACHE_MAX_BYTES="500000",
            KOVA_CACHE_PRUNE_NOW="1",
        )
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)
        self.assertEqual(self._run([exe], env=env).stdout.strip(), "ok")

        # Oldest synthetic files must be pruned first.
        self.assertFalse(oldest.exists(), "oldest CAS blob should have been pruned")
        self.assertTrue((cache_dir / "cas" / "v2" / "lru.prune.stamp").is_file())

        # Total bytes across the prunable cache areas must be <= 500000 bytes.
        prunable_bytes = 0
        for area in ("cas", "ac", "early", "link-actions-v2", "macho-hotpatch-v1", "projection-v1", "frontend-v1"):
            area_root = cache_dir / area
            if not area_root.exists():
                continue
            for p in area_root.rglob("*"):
                if not p.is_file():
                    continue
                rel = p.relative_to(cache_dir).as_posix()
                if rel.startswith("cas/v2/"):
                    continue
                prunable_bytes += p.stat().st_size
        self.assertLessEqual(prunable_bytes, 500_000)

        # Protected files must remain untouched.
        for p in (sock_placeholder, lock_file, root_lock, gen_pin):
            self.assertTrue(p.exists(), f"protected file {p} was deleted!")

        # Disabling quota (KOVA_CACHE_MAX_MB=0) must leave files intact.
        stay = old_blob_dir / ("d" * 64)
        stay.write_bytes(b"q" * 700_000)
        os.utime(stay, (now - 5000, now - 5000))
        env_disabled = dict(env, KOVA_CACHE_MAX_MB="0")
        env_disabled.pop("KOVA_CACHE_MAX_BYTES", None)
        exe2 = self.work / "hello2"
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe2], env=env_disabled)
        self.assertTrue(stay.exists(), "KOVA_CACHE_MAX_MB=0 must disable LRU pruning")

    @unittest.skipUnless(sys.platform == "darwin", "libkeel_rt.dylib is macOS-only")
    def test_debug_dylib_abi_binding_and_mismatch_detection(self) -> None:
        if not self.dylib.is_file():
            self.skipTest("libkeel_rt.dylib not present alongside compiler")

        rt_dir = self.work / "rt"
        rt_dir.mkdir()
        staged_dylib = rt_dir / "libkeel_rt.dylib"
        shutil.copy2(self.dylib, staged_dylib)

        src = self.work / "dbg.kova"
        src.write_text(
            'package main\nimport std.io.{println}\nfn main() { println("abi-ok") }\n',
            encoding="utf-8",
        )
        exe = self.work / "dbg-app"
        env = self._base_env(KEEL_RT_DYLIB=str(staged_dylib), KEEL_NOOP_FASTPATH="0")
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)

        libs = self._run(["otool", "-L", exe]).stdout
        self.assertIn("@rpath/libkeel_rt.dylib", libs)
        loads = self._run(["otool", "-l", exe]).stdout
        self.assertIn("__keel_rt_abi", loads)
        self.assertEqual(self._run([exe], env=env).stdout.strip(), "abi-ok")

        # Simulate toolchain upgrade replacing libkeel_rt.dylib with a different ABI UUID.
        _patch_macho_uuid_and_resign(staged_dylib)
        mismatch = self._run([exe], env=env, check=False)
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("runtime ABI mismatch", mismatch.stderr)

        # Link cache must detect the upgraded dylib ABI, relink, and produce a working binary.
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe], env=env)
        self.assertEqual(self._run([exe], env=env).stdout.strip(), "abi-ok")

        # Invalid dylib file must not crash linking; compiler falls back to static libkeel_rt.a.
        bad_dylib = rt_dir / "bad_libkeel_rt.dylib"
        bad_dylib.write_bytes(b"not-a-macho-dylib")
        exe_fallback = self.work / "dbg-fallback"
        env_bad = self._base_env(KEEL_RT_DYLIB=str(bad_dylib), KEEL_NOOP_FASTPATH="0")
        self._run([self.compiler, "build", src, "--opt=0", "-o", exe_fallback], env=env_bad)
        self.assertNotIn("libkeel_rt.dylib", self._run(["otool", "-L", exe_fallback]).stdout)
        self.assertEqual(self._run([exe_fallback], env=env_bad).stdout.strip(), "abi-ok")


if __name__ == "__main__":
    unittest.main()
