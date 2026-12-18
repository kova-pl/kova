"""M28 deterministic verification suite:
- Compiler static lint W0952 (arena_loop_growth)
- Compiler static lint W0953 (unbounded_ambient_arena)
- Runtime Arena Bloat Guard (--sanitize=mem / KOVA_ARENA_WARN_KB / KOVA_ARENA_WARN_MB)
  and ScopeArena.named / ScopeArena.scoped / scratch.step ergonomics.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def kova_bin() -> Path:
    override = os.environ.get("KOVA_BIN")
    if override:
        return Path(override).resolve()
    candidate = REPO_ROOT / "build" / "kova"
    assert candidate.exists(), f"missing compiled binary at {candidate}"
    return candidate


def run_kova(
    args: list[str],
    *,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    clear_warn_env: bool = True,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["KEEL_SOURCE_ROOT"] = str(REPO_ROOT)
    env["KOVA_STD_DIR"] = str(REPO_ROOT / "std")
    env["KEEL_NO_CACHE"] = "1"
    env.pop("KOVA_ZERO_KIR", None)
    if clear_warn_env:
        for key in ("KOVA_ARENA_WARN_KB", "KOVA_ARENA_WARN_MB", "KOVA_ARENA_WARN_BYTES", "KEEL_ARENA_WARN_BYTES"):
            env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(kova_bin()), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def combined(res: subprocess.CompletedProcess[str]) -> str:
    return (res.stdout or "") + "\n" + (res.stderr or "")


class M28ArenaLintAndBloatTests(unittest.TestCase):
    def test_w0952_fires_on_for_loop_allocating_into_outer_with_mem(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "w0952_for.kova"
            src.write_text(
                'import std.mem.{ArenaMgr, ByteSize}\n'
                'fn main() -> i64 {\n'
                '    let arena = ArenaMgr.new(ByteSize.b(262144))\n'
                '    defer arena.destroy()\n'
                '    let mut total: i64 = 0\n'
                '    with (mem: arena) {\n'
                '        for i in 0..100 {\n'
                '            let s = "hello-" + "world"\n'
                '            total += s.len() + i\n'
                '        }\n'
                '    }\n'
                '    return if total > 0 { 0 } else { 1 }\n'
                '}\n',
                encoding="utf-8",
            )
            res = run_kova(["check", str(src)], cwd=tmp)
            self.assertEqual(res.returncode, 0, combined(res))
            out = combined(res)
            self.assertIn("W0952", out)
            self.assertIn("ScopeArena.scoped", out)
            self.assertIn("scratch.step", out)

    def test_w0952_fires_on_while_loop_allocating_into_outer_with_mem(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "w0952_while.kova"
            src.write_text(
                'import std.mem.{ArenaMgr, ByteSize}\n'
                'fn main() -> i64 {\n'
                '    let arena = ArenaMgr.new(ByteSize.b(262144))\n'
                '    defer arena.destroy()\n'
                '    let mut i: i64 = 0\n'
                '    let mut total: i64 = 0\n'
                '    with (mem: arena) {\n'
                '        while i < 50 {\n'
                '            let s = "loop-" + "alloc"\n'
                '            total += s.len()\n'
                '            i += 1\n'
                '        }\n'
                '    }\n'
                '    return if total > 0 { 0 } else { 1 }\n'
                '}\n',
                encoding="utf-8",
            )
            res = run_kova(["check", str(src)], cwd=tmp)
            self.assertEqual(res.returncode, 0, combined(res))
            self.assertIn("W0952", combined(res))

    def test_w0952_silent_with_step_scoped_inner_with_reset_and_allow(self):
        cases = {
            "scratch_step": (
                'import std.mem.{ArenaMgr, ByteSize}\n'
                'import std.mem.scope_arena.{ScopeArena}\n'
                'fn main() -> i64 {\n'
                '    let outer = ArenaMgr.new(ByteSize.b(262144))\n'
                '    defer outer.destroy()\n'
                '    let mut scratch = ScopeArena.named(65536, "iter") catch { return 1 }\n'
                '    let mut total: i64 = 0\n'
                '    with (mem: outer) {\n'
                '        for i in 0..50 {\n'
                '            let n = scratch.step(|| -> i64 {\n'
                '                let s = "step-" + "ok"\n'
                '                return s.len()\n'
                '            })\n'
                '            total += n + i\n'
                '        }\n'
                '    }\n'
                '    return if total > 0 { 0 } else { 1 }\n'
                '}\n'
            ),
            "scope_arena_scoped": (
                'import std.mem.{ArenaMgr, ByteSize}\n'
                'import std.mem.scope_arena.{ScopeArena}\n'
                'fn main() -> i64 {\n'
                '    let outer = ArenaMgr.new(ByteSize.b(262144))\n'
                '    defer outer.destroy()\n'
                '    let mut total: i64 = 0\n'
                '    with (mem: outer) {\n'
                '        for i in 0..50 {\n'
                '            let n = ScopeArena.scoped(65536, || -> i64 {\n'
                '                let s = "scoped-" + "ok"\n'
                '                return s.len()\n'
                '            })\n'
                '            total += n + i\n'
                '        }\n'
                '    }\n'
                '    return if total > 0 { 0 } else { 1 }\n'
                '}\n'
            ),
            "inner_with_mem": (
                'import std.mem.{ArenaMgr, ByteSize}\n'
                'fn main() -> i64 {\n'
                '    let outer = ArenaMgr.new(ByteSize.b(262144))\n'
                '    defer outer.destroy()\n'
                '    let mut total: i64 = 0\n'
                '    with (mem: outer) {\n'
                '        for i in 0..50 {\n'
                '            let inner = ArenaMgr.new(ByteSize.b(65536))\n'
                '            defer inner.destroy()\n'
                '            with (mem: inner) {\n'
                '                let s = "inner-" + "ok"\n'
                '                total += s.len() + i\n'
                '            }\n'
                '        }\n'
                '    }\n'
                '    return if total > 0 { 0 } else { 1 }\n'
                '}\n'
            ),
            "explicit_reset": (
                'import std.mem.{BudgetArenaMgr, ByteSize}\n'
                'fn main() -> i64 {\n'
                '    let arena = BudgetArenaMgr.new(ByteSize.b(131072))\n'
                '    defer { unsafe(mem) { arena.destroy() } }\n'
                '    let mut total: i64 = 0\n'
                '    with (mem: arena) {\n'
                '        for i in 0..50 {\n'
                '            let s = "reset-" + "ok"\n'
                '            total += s.len() + i\n'
                '            unsafe(mem) { arena.reset() }\n'
                '        }\n'
                '    }\n'
                '    return if total > 0 { 0 } else { 1 }\n'
                '}\n'
            ),
            "allow_arena_growth": (
                'import std.mem.{ArenaMgr, ByteSize}\n'
                '@allow(arena_growth, reason: "bounded small fixed loop")\n'
                'fn main() -> i64 {\n'
                '    let arena = ArenaMgr.new(ByteSize.b(262144))\n'
                '    defer arena.destroy()\n'
                '    let mut total: i64 = 0\n'
                '    with (mem: arena) {\n'
                '        for i in 0..10 {\n'
                '            let s = "allowed-" + "ok"\n'
                '            total += s.len() + i\n'
                '        }\n'
                '    }\n'
                '    return if total > 0 { 0 } else { 1 }\n'
                '}\n'
            ),
            "allow_w0952": (
                'import std.mem.{ArenaMgr, ByteSize}\n'
                'fn main() -> i64 {\n'
                '    let arena = ArenaMgr.new(ByteSize.b(262144))\n'
                '    defer arena.destroy()\n'
                '    let mut total: i64 = 0\n'
                '    with (mem: arena) {\n'
                '        @allow(W0952, reason: "intentionally accumulating bounded batch")\n'
                '        for i in 0..10 {\n'
                '            let s = "allowed-" + "w0952"\n'
                '            total += s.len() + i\n'
                '        }\n'
                '    }\n'
                '    return if total > 0 { 0 } else { 1 }\n'
                '}\n'
            ),
            "pure_non_allocating_loop": (
                'import std.mem.{ArenaMgr, ByteSize}\n'
                'fn main() -> i64 {\n'
                '    let arena = ArenaMgr.new(ByteSize.b(65536))\n'
                '    defer arena.destroy()\n'
                '    let mut sum: i64 = 0\n'
                '    with (mem: arena) {\n'
                '        for i in 0..100 {\n'
                '            sum += i\n'
                '        }\n'
                '    }\n'
                '    return if sum == 4950 { 0 } else { 1 }\n'
                '}\n'
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for name, body in cases.items():
                with self.subTest(case=name):
                    src = tmp / f"{name}.kova"
                    src.write_text(body, encoding="utf-8")
                    res = run_kova(["check", str(src)], cwd=tmp)
                    self.assertEqual(res.returncode, 0, f"{name}:\n{combined(res)}")
                    self.assertNotIn("W0952", combined(res), f"{name} unexpectedly warned:\n{combined(res)}")

    def test_w0953_unbounded_ambient_arena_lint_and_suppression(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bad = tmp / "w0953_bad.kova"
            bad.write_text(
                'import std.mem.{ArenaMgr}\n'
                'fn main() -> i64 {\n'
                '    let arena = ArenaMgr.unbounded()\n'
                '    defer arena.destroy()\n'
                '    let n = with (mem: arena) {\n'
                '        let s = "unbounded-" + "ambient"\n'
                '        s.len()\n'
                '    }\n'
                '    return if n > 0 { 0 } else { 1 }\n'
                '}\n',
                encoding="utf-8",
            )
            r_bad = run_kova(["check", str(bad)], cwd=tmp)
            self.assertEqual(r_bad.returncode, 0, combined(r_bad))
            self.assertIn("W0953", combined(r_bad))
            self.assertIn("ScopeArena", combined(r_bad))

            bounded = tmp / "w0953_bounded.kova"
            bounded.write_text(
                'import std.mem.{ArenaMgr, ByteSize}\n'
                'fn main() -> i64 {\n'
                '    let arena = ArenaMgr.new(ByteSize.b(65536))\n'
                '    defer arena.destroy()\n'
                '    let n = with (mem: arena) {\n'
                '        let s = "bounded-" + "ambient"\n'
                '        s.len()\n'
                '    }\n'
                '    return if n > 0 { 0 } else { 1 }\n'
                '}\n',
                encoding="utf-8",
            )
            r_ok = run_kova(["check", str(bounded)], cwd=tmp)
            self.assertEqual(r_ok.returncode, 0, combined(r_ok))
            self.assertNotIn("W0953", combined(r_ok))

            for attr in (
                '@allow(unbounded_arena, reason: "approved unbounded batch")',
                '@allow(W0953, reason: "approved unbounded batch")',
            ):
                with self.subTest(attr=attr):
                    sup = tmp / f"w0953_sup_{abs(hash(attr))}.kova"
                    sup.write_text(
                        'import std.mem.{ArenaMgr}\n'
                        f'{attr}\n'
                        'fn main() -> i64 {\n'
                        '    let arena = ArenaMgr.unbounded()\n'
                        '    defer arena.destroy()\n'
                        '    let n = with (mem: arena) { 1 }\n'
                        '    return n - 1\n'
                        '}\n',
                        encoding="utf-8",
                    )
                    r_sup = run_kova(["check", str(sup)], cwd=tmp)
                    self.assertEqual(r_sup.returncode, 0, combined(r_sup))
                    self.assertNotIn("W0953", combined(r_sup))

    def test_runtime_arena_bloat_guard_and_ergonomics(self):
        test_file = str(REPO_ROOT / "tests" / "m28_arena_bloat_and_ergonomics_test.kova")

        # 1. With KOVA_ARENA_WARN_KB=64 and --sanitize=mem: must emit bloat warnings for
        # monotonic un-reset arenas, zero warnings for scoped/step arenas, and pass with 0 leaks.
        san = run_kova(
            ["run", "--sanitize=mem", test_file],
            extra_env={"KOVA_ARENA_WARN_KB": "64"},
        )
        self.assertEqual(san.returncode, 0, combined(san))
        self.assertIn("M28_ARENA_BLOAT_PASS", san.stdout)
        self.assertIn('[kova:mem] ARENA BLOAT WARNING: arena "monotonic_leak_demo"', san.stderr)
        self.assertIn('[kova:mem] ARENA BLOAT WARNING: arena "monotonic_mgr_demo"', san.stderr)
        self.assertIn("resets=0", san.stderr)
        self.assertIn("ScopeArena.scoped", san.stderr)
        self.assertNotIn('arena "bounded_step_scratch"', san.stderr)
        self.assertNotIn('arena "scoped"', san.stderr)

        # 2. Normal release run (no --sanitize=mem, no KOVA_ARENA_WARN_*): zero bloat warnings.
        normal = run_kova(["run", test_file])
        self.assertEqual(normal.returncode, 0, combined(normal))
        self.assertIn("M28_ARENA_BLOAT_PASS", normal.stdout)
        self.assertNotIn("ARENA BLOAT WARNING", normal.stderr)


if __name__ == "__main__":
    unittest.main()
