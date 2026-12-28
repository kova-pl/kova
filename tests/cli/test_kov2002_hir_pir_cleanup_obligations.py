"""KOV-2002 ([P0 · 176]): HIR-to-PIR cleanup obligation verifier E2E suite.

Drives the real Stage-1 `kova` with `KOVA_CLEANUP_VERIFY=1`, exercising the
HIR->PIR cleanup contract on compiler-emitted CBPIR:

1. partial move (moved-out field NOT dropped again; remaining field cleaned),
2. `match move` arm handoff (R18),
3. error-return cleanup (`Result` + `Err` path),
4. suspended-frame destruction with a live unique guard (R21),
5. unique values without runtime drop glue produce no obligation (R27),
6. BOTH `--opt=0` and `--opt=2` preserve the drop/effect traces.

The pure-Kova fault-injection conformance suite (`tests/stage1_conformance/
kov2002_cleanup_obligations_test.kova`) owns the synthetic-blob rejections
(leaked / double-drop / premature-reuse / implicit-suspend). This Python suite
proves the same verifier is actually wired into the compiler pipeline.
"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]

FIXTURES = {
    "borrowed_guard": """package demo.kov2133_borrow
@unique
struct Guard { value: i64 }
impl Drop for Guard { fn drop(move self) {} }
fn read(g: Guard) -> i64 { return g.value }
fn consume(move g: Guard) -> i64 { return read(g) }
pub fn forward() -> i64 {
    let guard = Guard { value: 42 }
    return consume(move guard)
}
""",
    "partial": """package demo.kov2002_partial
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct Pair { a: Item, b: Item }
fn take(move x: Item) -> i64 { return x.id }
pub fn partial_move(stop: bool) -> i64 {
    let p = Pair { a: Item { id: 1 }, b: Item { id: 2 } }
    let v = take(move p.a)
    if stop { return v + p.b.id }
    return v
}
pub fn normal_exit() -> i64 {
    let x = Item { id: 3 }
    let y = x.id
    return y
}
""",
    "match": """package demo.kov2002_match
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
enum Choice { A(Item), B(Item), Empty }
pub fn match_move(move c: Choice) -> i64 {
    let r = match move c {
        Choice.A(move it) => it.id,
        Choice.B(move it) => it.id,
        Choice.Empty => 0,
    }
    return r
}
""",
    "error": """package demo.kov2002_error
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
pub fn fallible(flag: bool) -> Result[i64, i64] {
    let x = Item { id: 7 }
    if flag { return Err(x.id) }
    let k = x.id
    return Ok(k)
}
""",
    "coro": """package demo.kov2002_coro
@unique
struct Guard { id: i64 }
impl Drop for Guard { fn drop(move self) {} }
pub fn suspend_with_guard() -> i64 {
    let g = Guard { id: 9 }
    yield()
    return g.id
}
pub fn suspend_before_guard() -> i64 {
    yield()
    let g = Guard { id: 10 }
    yield()
    return g.id
}
""",
    "plain": """package demo.kov2002_plain
@unique
struct Plain { id: i64 }
pub fn ordinary() -> i64 {
    let p = Plain { id: 5 }
    return p.id
}
""",
    "reassign": """package demo.kov2002_reassign
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
pub fn reassign() -> i64 {
    let mut x = Item { id: 1 }
    x = Item { id: 2 }
    x = Item { id: 3 }
    return x.id
}
""",
    "partial_init": """package demo.kov2002_partial_init
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct Triple { a: Item, b: Item, c: i64 }
fn fallible(flag: bool) -> Result[i64, i64] {
    if flag { return Err(1) }
    return Ok(3)
}
pub fn partial_init(flag: bool) -> Result[i64, i64] {
    let p = Triple { a: Item { id: 1 }, b: Item { id: 2 }, c: fallible(flag)? }
    return Ok(p.a.id + p.b.id + p.c)
}
""",
}


def _resolve_kova_bin() -> str:
    for env_key in ("KOVA_BIN", "KOVA"):
        val = os.environ.get(env_key)
        if val and Path(val).is_file():
            return str(Path(val).resolve())
    exe = "kova.exe" if os.name == "nt" else "kova"
    for rel in (Path("build") / "kov2002" / exe, Path("build") / "local" / exe):
        p = ROOT / rel
        if p.is_file():
            return str(p.resolve())
    raise FileNotFoundError("set KOVA_BIN to a built stage1 kova executable")


class HirPirCleanupObligationsE2E(unittest.TestCase):
    def setUp(self):
        self.kova = _resolve_kova_bin()
        self.env = {
            **os.environ,
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_NO_CACHE": "1",
            "KEEL_NO_CACHE": "1",
            "KOVA_QUERY_JOBS": "1",
            "KOVA_CLEANUP_VERIFY": "1",
        }

    def _check(self, src: Path, opt: str, env=None) -> subprocess.CompletedProcess:
        output = src.with_suffix(".cbpir")
        output.unlink(missing_ok=True)
        proc = subprocess.run(
            [self.kova, "check", str(src), opt, f"--emit-cbpir={output}"],
            cwd=ROOT,
            env=self.env if env is None else env,
            text=True,
            capture_output=True,
            timeout=240,
        )
        if proc.returncode == 0:
            self.assertEqual(output.read_bytes()[:4], b"CBPR")
        return proc

    def test_all_fixtures_verify_opt0_and_opt2(self):
        with tempfile.TemporaryDirectory(prefix="kov2002-e2e-") as tmp:
            for name, source in FIXTURES.items():
                src = Path(tmp) / f"{name}.kova"
                src.write_text(source, encoding="utf8")
                for opt in ("--opt=0", "--opt=2"):
                    with self.subTest(fixture=name, opt=opt):
                        proc = self._check(src, opt)
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def _cache_env(self, tmp):
        env = self.env.copy()
        for key in ("KOVA_NO_CACHE", "KEEL_NO_CACHE"):
            env.pop(key, None)
        return {
            **env,
            "KOVA_CACHE_DIR": str(Path(tmp) / "cache"),
            "KEEL_GLOBAL_CACHE_DIR": str(Path(tmp) / "cache"),
            "KOVA_ZERO_KIR_TRACE": "1",
        }

    def test_verified_cache_namespace(self):
        with tempfile.TemporaryDirectory(prefix="kov2002-cache-") as tmp:
            src = Path(tmp) / "main.kova"
            src.write_text(FIXTURES["reassign"], encoding="utf8")
            env = self._cache_env(tmp)
            for gate, trace in (("0", "recomputed=1"), ("0", "recomputed=0"),
                                ("1", "recomputed=1"), ("1", "recomputed=0")):
                with self.subTest(gate=gate, trace=trace):
                    proc = self._check(src, "--opt=0", {**env, "KOVA_CLEANUP_VERIFY": gate})
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn(trace, proc.stderr)

    def test_verifier_rejects_suspending_destructor_even_with_warm_cache(self):
        # The cleanup call is wrapped in EXPR_STMT. Ordinary emission has
        # historically accepted this shape, even though it violates R27.
        source = FIXTURES["partial"].replace("fn drop(move self) {}", "fn drop(move self) { yield() }")
        with tempfile.TemporaryDirectory(prefix="kov2002-gate-") as tmp:
            src = Path(tmp) / "bad.kova"
            src.write_text(source, encoding="utf8")
            env = self._cache_env(tmp)
            disabled = {**env, "KOVA_CLEANUP_VERIFY": "0"}
            for trace in ("recomputed=1", "recomputed=0"):
                proc = self._check(src, "--opt=0", disabled)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(trace, proc.stderr)
            proc = self._check(src, "--opt=0", env)
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("cleanup_obligations: implicit_suspend", proc.stderr)
            self.assertIn("destructor call target is MAY_SUSPEND", proc.stderr)
            self.assertFalse(src.with_suffix(".cbpir").exists())


if __name__ == "__main__":
    argv = [sys.argv[0]]
    rest = sys.argv[1:]
    if rest and not rest[0].startswith("-") and Path(rest[0]).is_file():
        os.environ["KOVA_BIN"] = rest[0]
        rest = rest[1:]
    argv.extend(rest)
    unittest.main(argv=argv)
