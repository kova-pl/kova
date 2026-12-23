"""CLI & E2E tests for @multiversion function multi-versioning and runtime CPUID dispatch."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def _find_objdump() -> str | None:
    for candidate in (
        shutil.which("llvm-objdump"),
        "/opt/homebrew/opt/llvm/bin/llvm-objdump",
        "/usr/local/opt/llvm/bin/llvm-objdump",
        shutil.which("objdump"),
    ):
        if candidate and Path(candidate).exists():
            return str(candidate)
    return None


class MultiversionDispatchTests(unittest.TestCase):
    def _run_kova(self, args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(KOVA), *args],
            cwd=cwd,
            env={**os.environ, "KEEL_FRONTEND_CACHE": "0", "KOVA_NO_CACHE": "1"},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_invalid_multiversion_diagnostics(self) -> None:
        cases = [
            (
                "on_struct",
                """\
package mv_neg_struct
@multiversion
struct Bad { x: i64 }
fn main() -> i64 { return 0 }
""",
            ),
            (
                "unknown_arch",
                """\
package mv_neg_arch
@multiversion(sparc = ["v9"])
fn work(x: i64) -> i64 { return x + 1 }
fn main() -> i64 { return work(1) }
""",
            ),
            (
                "unknown_level",
                """\
package mv_neg_level
@multiversion(x86_64 = ["avx99"])
fn work(x: i64) -> i64 { return x + 1 }
fn main() -> i64 { return work(1) }
""",
            ),
            (
                "on_extern",
                """\
package mv_neg_extern
@multiversion
extern "C" fn puts(s: *const u8) -> i32
fn main() -> i64 { return 0 }
""",
            ),
        ]
        for label, source in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory(prefix=f"kova-mv-{label}-") as directory:
                    path = Path(directory) / "case.kova"
                    path.write_text(source, encoding="utf-8")
                    res = self._run_kova(["check", str(path)], directory)
                    self.assertNotEqual(
                        res.returncode, 0, f"{label} should be rejected: {res.stdout}\n{res.stderr}"
                    )

    def test_suspending_multiversion_rejected(self) -> None:
        source = """\
package mv_suspend

extern "C" fn keel_coro_yield()

@multiversion
fn work() -> i64 {
    unsafe { keel_coro_yield() }
    return 1
}

fn main() -> i64 { return work() }
"""
        with tempfile.TemporaryDirectory(prefix="kova-mv-suspend-") as directory:
            src = Path(directory) / "main.kova"
            src.write_text(source, encoding="utf-8")
            res = self._run_kova(["build", str(src)], directory)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(
                "@multiversion is not supported on suspending functions; mark `work` with @no_suspend",
                res.stdout + res.stderr,
            )

    def test_multiversion_single_binary_dispatch_and_override(self) -> None:
        source = """\
package mv_e2e

import std.fmt.{fmt_i64, fmt_u64}
import std.io.{println}
import std.sys.cpu_features.{cpu_features, has_x86_v2, has_x86_v3, has_arm64_neon}

@multiversion(x86_64 = ["v2", "v3"], aarch64 = ["neon", "dotprod"])
@no_suspend
fn dot_accum(n: i64) -> i64 {
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < n {
        acc = acc + ((i * 3) ^ (i + 7))
        i += 1
    }
    return acc
}

@multiversion
@no_suspend
fn saxpy_sum(n: i64) -> i64 {
    let mut sum: i64 = 0
    let mut i: i64 = 0
    while i < n {
        sum = sum + (i * 5 + 11)
        i += 1
    }
    return sum
}

fn main() -> i32 {
    let cf = cpu_features()
    let a = dot_accum(256)
    let b = saxpy_sum(256)
    let _ = has_x86_v2()
    let _ = has_x86_v3()
    let _ = has_arm64_neon()
    println(fmt_i64(a) + ":" + fmt_i64(b) + ":" + fmt_u64(cf.mask))
    return 0
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-mv-e2e-") as directory:
            src = Path(directory) / "main.kova"
            exe = Path(directory) / "mv_e2e"
            src.write_text(source, encoding="utf-8")
            build_args = ["build", str(src), "--release", "-o", str(exe)]
            if platform.machine() in ("x86_64", "AMD64"):
                build_args.append("--cpu=x86-64-v2")
            res = self._run_kova(build_args, directory)
            self.assertEqual(res.returncode, 0, f"build failed:\n{res.stdout}\n{res.stderr}")

            run_default = subprocess.run(
                [str(exe)], capture_output=True, text=True, timeout=30, check=True
            )
            run_v2 = subprocess.run(
                [str(exe)],
                env={**os.environ, "KOVA_CPU_MAX_LEVEL": "v2"},
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            run_generic = subprocess.run(
                [str(exe)],
                env={**os.environ, "KOVA_CPU_MAX_LEVEL": "generic"},
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )

            parts_def = run_default.stdout.strip().split(":")
            parts_v2 = run_v2.stdout.strip().split(":")
            parts_gen = run_generic.stdout.strip().split(":")
            self.assertEqual(parts_def[:2], parts_v2[:2])
            self.assertEqual(parts_def[:2], parts_gen[:2])
            self.assertEqual(parts_gen[2], "0")

            objdump = _find_objdump()
            if objdump is not None:
                dis = subprocess.run(
                    [objdump, "-d", str(exe)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=True,
                )
                self.assertIn("$mv_base", dis.stdout)
                if platform.machine() in ("x86_64", "AMD64"):
                    self.assertIn("$mv_x86_v2", dis.stdout)
                    self.assertIn("$mv_x86_v3", dis.stdout)
                elif platform.machine() in ("arm64", "aarch64"):
                    self.assertIn("$mv_arm64_neon", dis.stdout)
                    self.assertIn("$mv_arm64_dotprod", dis.stdout)


if __name__ == "__main__":
    unittest.main()
