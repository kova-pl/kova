"""Targeted tests for M15 Track 3: Selective Debug (--opt=0) Polymorphic / Witness Lowering."""

from __future__ import annotations

import os
from pathlib import Path
import re
import resource
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from bench_m13_workload import expected_output, generate  # noqa: E402


def _raise_stack_limit() -> None:
    if sys.platform != "darwin":
        return
    stack = 32 * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    if 0 < soft < stack and (hard == resource.RLIM_INFINITY or hard >= stack):
        resource.setrlimit(resource.RLIMIT_STACK, (stack, hard))


def _resolve_compiler() -> Path | None:
    candidates: list[Path] = []
    if os.environ.get("KOVA_BIN"):
        candidates.append(Path(os.environ["KOVA_BIN"]).resolve())
    if os.environ.get("KOVA_BUILD_DIR"):
        bdir = Path(os.environ["KOVA_BUILD_DIR"]).resolve()
        candidates.extend([bdir / "kova-stage3", bdir / "kova"])
    for rel in ("build-iter/kova", "build/kova-stage3", "build/kova", "build-cmake/kova"):
        candidates.append(ROOT / rel)
    for exe in candidates:
        if exe.is_file():
            return exe
    return None


def _nm_symbols(binary: Path) -> list[str]:
    out = subprocess.check_output(["nm", str(binary)], text=True)
    return out.splitlines()


def _error_codes(output: str) -> list[str]:
    return re.findall(r"error\[(E\d+)\]", output)


class M15DebugPolyGenericsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _raise_stack_limit()
        cls.compiler = _resolve_compiler()
        if cls.compiler is None:
            raise unittest.SkipTest("kova compiler binary not found")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-m15-debug-poly-")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()

    def _env(self, cache_root: Path | None = None, **overrides: str) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "KEEL_DEBUG_MONO",
            "KEEL_DEBUG_POLY_OPT0",
            "KEEL_GLOBAL_CACHE_DIR",
            "KEEL_LOCAL_CACHE_DIR",
            "KEEL_BRIDGE_WORKER_CACHE_DIR",
        ):
            env.pop(key, None)
        croot = cache_root or self.work
        env["KEEL_SOURCE_ROOT"] = str(ROOT)
        env["KEEL_INSTALLED_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KEEL_STD_DIR"] = str(ROOT / "std")
        env["KEEL_GLOBAL_CACHE_DIR"] = str(croot / "global-cache")
        env["KEEL_LOCAL_CACHE_DIR"] = str(croot / "local-cache")
        env["KEEL_BRIDGE_WORKER_CACHE_DIR"] = str(croot / "bridge-cache")
        env.update(overrides)
        return env

    def _build_and_run(
        self,
        source: str | Path,
        profile: str = "debug",
        env_overrides: dict[str, str] | None = None,
        cache_root: Path | None = None,
        out_name: str = "app",
    ) -> tuple[Path, str]:
        if isinstance(source, str):
            src_path = self.work / f"{out_name}.kova"
            src_path.write_text(source, encoding="utf-8")
            cwd = self.work
            target = str(src_path)
        else:
            cwd = source
            target = "."
        out_bin = self.work / out_name
        opt_flag = "--release" if profile == "release" else f"--opt={profile}" if profile.isdigit() else "--opt=0"
        cmd = [str(self.compiler), "build", target, opt_flag, "-o", str(out_bin)]
        env = self._env(cache_root=cache_root, **(env_overrides or {}))
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            self.fail(f"build failed ({cmd}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        run_out = subprocess.check_output([str(out_bin)], cwd=cwd, env=env, text=True, timeout=30).strip()
        return out_bin, run_out

    def _build_expect_fail(
        self,
        source: str,
        profile: str,
        env_overrides: dict[str, str] | None = None,
        tag: str = "fail",
    ) -> tuple[int, str]:
        src_path = self.work / f"{tag}.kova"
        src_path.write_text(source, encoding="utf-8")
        out_bin = self.work / f"{tag}.out"
        opt_flag = "--release" if profile == "release" else "--opt=0"
        cmd = [str(self.compiler), "build", str(src_path), opt_flag, "-o", str(out_bin)]
        env = self._env(cache_root=self.work / f"cache-{tag}-{profile}", **(env_overrides or {}))
        proc = subprocess.run(cmd, cwd=self.work, env=env, capture_output=True, text=True, timeout=120)
        return proc.returncode, (proc.stdout + "\n" + proc.stderr)

    def test_c_debug_polymorphic_once_and_mono_toggle_and_release_untouched(self):
        proj = self.work / "c_proj"
        proj.mkdir()
        generate(proj, "C", "kova")
        expected = str(expected_output("C"))

        # 1) Default --opt=0: emits 1 polymorphic fold per package (12 total), 0 cleanup helpers.
        bin_poly, out_poly = self._build_and_run(proj, profile="debug", cache_root=proj, out_name="c_poly")
        self.assertEqual(out_poly, expected)
        syms_poly = _nm_symbols(bin_poly)
        fold_poly = [s for s in syms_poly if "kova_fn_fold" in s]
        self.assertEqual(len(fold_poly), 12, f"expected 12 polymorphic fold bodies, got {len(fold_poly)}: {fold_poly[:10]}")
        self.assertTrue(all("$poly$" in s for s in fold_poly), f"expected $poly$ symbols: {fold_poly}")
        self.assertEqual(sum(1 for s in syms_poly if "$dyn.cleanup" in s), 0)

        # 2) Toggle KEEL_DEBUG_MONO=1 in the SAME workspace/cache: restores 384 monomorphized copies
        #    (verifying noop/frontend caches do not serve stale polymorphic output).
        bin_mono, out_mono = self._build_and_run(
            proj, profile="debug", env_overrides={"KEEL_DEBUG_MONO": "1"}, cache_root=proj, out_name="c_poly"
        )
        self.assertEqual(out_mono, expected)
        syms_mono = _nm_symbols(bin_mono)
        fold_mono = [s for s in syms_mono if "kova_fn_fold" in s]
        self.assertEqual(len(fold_mono), 384, f"expected 384 monomorphized fold bodies, got {len(fold_mono)}")
        self.assertFalse(any("$poly$" in s for s in fold_mono))

        # 3) Toggle back to default --opt=0 in the SAME workspace/cache: restores 12 polymorphic bodies.
        bin_poly2, out_poly2 = self._build_and_run(proj, profile="debug", cache_root=proj, out_name="c_poly")
        self.assertEqual(out_poly2, expected)
        syms_poly2 = _nm_symbols(bin_poly2)
        fold_poly2 = [s for s in syms_poly2 if "kova_fn_fold" in s]
        self.assertEqual(len(fold_poly2), 12)

        # 4) Release (--release) is 100% untouched (no $poly$ symbols).
        bin_rel, out_rel = self._build_and_run(proj, profile="release", out_name="c_rel")
        self.assertEqual(out_rel, expected)
        syms_rel = _nm_symbols(bin_rel)
        self.assertFalse(any("$poly$" in s for s in syms_rel), "Release build must not emit $poly$ functions")

    def test_inferred_multi_param_non_struct_and_coexistence_with_explicit_dyn(self):
        src = """package main
import std.io.{println}

trait Step {
    fn step(self, x: i64) -> i64
}

struct Add { k: i64 }
struct Mul { k: i64 }

impl Step for Add {
    fn step(self, x: i64) -> i64 { return x + self.k }
}
impl Step for Mul {
    fn step(self, x: i64) -> i64 { return x * self.k }
}
impl Step for i64 {
    fn step(self, x: i64) -> i64 { return x + self }
}

fn apply_one[T: Step](op: T, v: i64) -> i64 {
    return op.step(v)
}

fn combine_two[A: Step, B: Step](a: A, b: B, v: i64) -> i64 {
    return b.step(a.step(v))
}

fn call_explicit_dyn(d: dyn Step, v: i64) -> i64 {
    return d.step(v)
}

@io
pub fn main() -> i64 {
    let r1 = apply_one(Add { k: 5 }, 10)
    let r2 = apply_one[Mul](Mul { k: 3 }, r1)
    let r3 = apply_one[i64](7, r2)
    let r4 = combine_two(Add { k: 2 }, Mul { k: 4 }, r3)
    let r5 = combine_two(Mul { k: 2 }, Add { k: 1 }, r4)
    let d: dyn Step = Add { k: 9 }
    let r6 = call_explicit_dyn(d, r5)
    println(f"{r6}")
    return 0
}
"""
        # Expected: r1=15, r2=45, r3=52, r4=(52+2)*4=216, r5=216*2+1=433, r6=442
        bin_dbg, out_dbg = self._build_and_run(src, profile="debug", out_name="multi_dbg")
        bin_rel, out_rel = self._build_and_run(src, profile="release", out_name="multi_rel")
        self.assertEqual(out_dbg, "442")
        self.assertEqual(out_rel, "442")
        syms = _nm_symbols(bin_dbg)
        apply_syms = [s for s in syms if "kova_fn_apply_one" in s]
        combine_syms = [s for s in syms if "kova_fn_combine_two" in s]
        self.assertEqual(len(apply_syms), 1, f"expected 1 polymorphic apply_one, got {apply_syms}")
        self.assertEqual(len(combine_syms), 1, f"expected 1 polymorphic combine_two, got {combine_syms}")
        self.assertIn("$poly$", apply_syms[0])
        self.assertIn("$poly$", combine_syms[0])

    def test_ineligible_generics_fail_closed_to_monomorphization(self):
        src = """package main
import std.io.{println}

trait Step {
    fn step(self, x: i64) -> i64
}

trait FastStep {
    @no_suspend
    fn fast_step(self, x: i64) -> i64
}

trait MutStep {
    fn bump(mut self, x: i64) -> i64
}

struct PlainA { v: i64 }
struct PlainB { v: i64 }
impl Step for PlainA { fn step(self, x: i64) -> i64 { return x + self.v } }
impl Step for PlainB { fn step(self, x: i64) -> i64 { return x + self.v * 2 } }
impl FastStep for PlainA {
    @no_suspend
    fn fast_step(self, x: i64) -> i64 { return x + self.v }
}
impl FastStep for PlainB {
    @no_suspend
    fn fast_step(self, x: i64) -> i64 { return x + self.v * 2 }
}

impl MutStep for PlainA { fn bump(mut self, x: i64) -> i64 { self.v = self.v + 1; return x + self.v } }
impl MutStep for PlainB { fn bump(mut self, x: i64) -> i64 { self.v = self.v + 2; return x + self.v } }

@unique
struct OwnedOp { v: i64 }
impl Drop for OwnedOp {
    @no_suspend
    fn drop(move self) {
        let _ = self.v
    }
}
impl Step for OwnedOp {
    fn step(self, x: i64) -> i64 { return x + self.v }
}

// 1) Eligible for PlainA/PlainB, but MUST fail-closed to mono for @unique OwnedOp
fn run_step[T: Step](op: T, x: i64) -> i64 {
    return op.step(x)
}

// 1b) Consuming move parameter + @unique Drop struct -> ineligible
fn consume_step[T: Step](move op: T, x: i64) -> i64 {
    return op.step(x)
}

// 2) Generic return type -> ineligible
fn identity_step[T: Step](op: T) -> T {
    return op
}

// 3) Copy/rebind of T in body -> ineligible (would break if lowered to unique dyn)
fn rebind_step[T: Step](op: T, x: i64) -> i64 {
    let copy = op
    return copy.step(op.step(x))
}

// 4) Trait with mut self -> ineligible
fn run_mut[T: MutStep](mut op: T, x: i64) -> i64 {
    return op.bump(x)
}

// 5) Const generic -> ineligible
fn with_const[T: Step, const N: usize](op: T, x: i64) -> i64 {
    return op.step(x) + builtin.bitcast[i64](N)
}

// 6) builtin.size_of[T]() in body -> ineligible
fn sized_step[T: Step](op: T, x: i64) -> i64 {
    return op.step(x) + builtin.size_of[T]()
}

// 7) comptime fn generic -> ineligible
comptime fn ct_step[T: Step](op: T, x: i64) -> i64 {
    return op.step(x)
}

// 8) @no_suspend generic -> ineligible
@no_suspend
fn nosuspend_step[T: FastStep](op: T, x: i64) -> i64 {
    return op.fast_step(x)
}

// 9) @no_suspend caller calling eligible generic -> caller must fail-closed to mono
fn run_fast[T: FastStep](op: T, x: i64) -> i64 {
    return op.fast_step(x)
}

@no_suspend
fn nosuspend_caller(x: i64) -> i64 {
    let a = PlainA { v: 3 }
    return run_fast(a, x)
}

// 10) Multi-bound type parameter -> ineligible
fn multi_bound[T: Step + FastStep](op: T, x: i64) -> i64 {
    return op.step(op.fast_step(x))
}

@io
pub fn main() -> i64 {
    let a = PlainA { v: 1 }
    let b = PlainB { v: 2 }
    let mut acc: i64 = 0
    acc = run_step(a, acc)
    acc = run_step(b, acc)
    let owned = OwnedOp { v: 10 }
    acc = consume_step(move owned, acc)
    acc = consume_step(PlainA { v: 11 }, acc)
    let a2 = identity_step(PlainA { v: 3 })
    let b2 = identity_step(PlainB { v: 4 })
    acc = acc + a2.step(0) + b2.step(0)
    acc = rebind_step(PlainA { v: 2 }, acc)
    acc = rebind_step(PlainB { v: 3 }, acc)
    acc = run_mut(PlainA { v: 1 }, acc)
    acc = run_mut(PlainB { v: 2 }, acc)
    acc = with_const[PlainA, 5](PlainA { v: 1 }, acc)
    acc = with_const[PlainB, 7](PlainB { v: 1 }, acc)
    acc = sized_step(PlainA { v: 2 }, acc)
    acc = sized_step(PlainB { v: 3 }, acc)
    acc = ct_step(PlainA { v: 1 }, acc)
    acc = ct_step(PlainB { v: 2 }, acc)
    acc = nosuspend_step(PlainA { v: 4 }, acc)
    acc = nosuspend_step(PlainB { v: 5 }, acc)
    acc = nosuspend_caller(acc)
    acc = run_fast(PlainA { v: 5 }, acc)
    acc = run_fast(PlainB { v: 6 }, acc)
    acc = multi_bound(PlainA { v: 2 }, acc)
    acc = multi_bound(PlainB { v: 3 }, acc)
    println(f"{acc}")
    return 0
}
"""
        bin_dbg, out_dbg = self._build_and_run(src, profile="debug", out_name="inelig_dbg")
        bin_mono, out_mono = self._build_and_run(
            src, profile="debug", env_overrides={"KEEL_DEBUG_MONO": "1"}, out_name="inelig_mono"
        )
        bin_rel, out_rel = self._build_and_run(src, profile="release", out_name="inelig_rel")
        self.assertEqual(out_dbg, out_rel)
        self.assertEqual(out_mono, out_rel)

        syms = _nm_symbols(bin_dbg)
        # Ineligible functions must NOT have $poly$
        for fn_name in ("consume_step", "identity_step", "rebind_step", "run_mut", "with_const", "sized_step", "ct_step", "nosuspend_step", "multi_bound"):
            fn_syms = [s for s in syms if f"kova_fn_{fn_name}" in s]
            self.assertGreaterEqual(len(fn_syms), 2, f"expected monomorphized copies for {fn_name}, got {fn_syms}")
            self.assertFalse(any("$poly$" in s for s in fn_syms), f"{fn_name} must not lower polymorphically: {fn_syms}")

        # run_step should have exactly 1 $poly$ body (for PlainA/PlainB in main)
        run_step_syms = [s for s in syms if "kova_fn_run_step" in s]
        self.assertEqual(len(run_step_syms), 1, f"expected 1 $poly$ run_step in {run_step_syms}")
        self.assertIn("$poly$", run_step_syms[0])
        # run_fast should have 1 $poly$ body (for main) plus monomorphized PlainA (for @no_suspend caller)
        run_fast_syms = [s for s in syms if "kova_fn_run_fast" in s]
        self.assertTrue(any("$poly$" in s for s in run_fast_syms), f"expected $poly$ run_fast in {run_fast_syms}")
        self.assertTrue(any("PlainA" in s for s in run_fast_syms), f"expected monomorphized PlainA in {run_fast_syms}")
        consume_syms = [s for s in syms if "kova_fn_consume_step" in s]
        self.assertTrue(any("OwnedOp" in s for s in consume_syms), f"expected monomorphized OwnedOp in {consume_syms}")

    def test_identical_static_diagnostics_vs_release_and_mono(self):
        cases = {
            "missing_trait_impl": """package main
trait Step { fn step(self, x: i64) -> i64 }
struct Bad { x: i64 }
fn fold[T: Step](op: T, start: i64) -> i64 { return op.step(start) }
pub fn main() -> i64 { return fold[Bad](Bad { x: 1 }, 0) }
""",
            "explicit_type_arg_mismatch": """package main
trait Step { fn step(self, x: i64) -> i64 }
struct OpA { v: i64 }
struct OpB { v: i64 }
impl Step for OpA { fn step(self, x: i64) -> i64 { return x + self.v } }
impl Step for OpB { fn step(self, x: i64) -> i64 { return x + self.v } }
fn fold[T: Step](op: T, start: i64) -> i64 { return op.step(start) }
pub fn main() -> i64 { return fold[OpA](OpB { v: 1 }, 0) }
""",
            "conflicting_inferred_args": """package main
trait Step { fn step(self, x: i64) -> i64 }
struct OpA { v: i64 }
struct OpB { v: i64 }
impl Step for OpA { fn step(self, x: i64) -> i64 { return x + self.v } }
impl Step for OpB { fn step(self, x: i64) -> i64 { return x + self.v } }
fn pair[T: Step](a: T, b: T, x: i64) -> i64 { return b.step(a.step(x)) }
pub fn main() -> i64 { return pair(OpA { v: 1 }, OpB { v: 2 }, 0) }
""",
            "wrong_arity": """package main
trait Step { fn step(self, x: i64) -> i64 }
struct OpA { v: i64 }
impl Step for OpA { fn step(self, x: i64) -> i64 { return x + self.v } }
fn fold[T: Step](op: T, start: i64) -> i64 { return op.step(start) }
pub fn main() -> i64 { return fold[OpA](OpA { v: 1 }) }
""",
            "missing_method_in_body": """package main
trait Step { fn step(self, x: i64) -> i64 }
struct OpA { v: i64 }
impl Step for OpA { fn step(self, x: i64) -> i64 { return x + self.v } }
fn fold[T: Step](op: T, start: i64) -> i64 { return op.nope(start) }
pub fn main() -> i64 { return fold[OpA](OpA { v: 1 }, 0) }
""",
            "wrong_method_arg_in_body": """package main
trait Step { fn step(self, x: i64) -> i64 }
struct OpA { v: i64 }
impl Step for OpA { fn step(self, x: i64) -> i64 { return x + self.v } }
fn fold[T: Step](op: T, start: i64) -> i64 { return op.step("bad") }
pub fn main() -> i64 { return fold[OpA](OpA { v: 1 }, 0) }
""",
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                rc_dbg, out_dbg = self._build_expect_fail(src, "debug", tag=name)
                rc_mono, out_mono = self._build_expect_fail(
                    src, "debug", env_overrides={"KEEL_DEBUG_MONO": "1"}, tag=name + "_mono"
                )
                rc_rel, out_rel = self._build_expect_fail(src, "release", tag=name + "_rel")
                self.assertNotEqual(rc_dbg, 0, f"{name}: debug unexpectedly succeeded")
                self.assertNotEqual(rc_mono, 0, f"{name}: debug-mono unexpectedly succeeded")
                self.assertNotEqual(rc_rel, 0, f"{name}: release unexpectedly succeeded")
                codes_dbg = _error_codes(out_dbg)
                codes_mono = _error_codes(out_mono)
                codes_rel = _error_codes(out_rel)
                self.assertTrue(codes_dbg, f"{name}: no error codes in debug output:\n{out_dbg}")
                self.assertEqual(codes_dbg, codes_rel, f"{name}: debug {codes_dbg} != release {codes_rel}\nDBG:\n{out_dbg}\nREL:\n{out_rel}")
                self.assertEqual(codes_dbg, codes_mono, f"{name}: debug {codes_dbg} != mono {codes_mono}\nDBG:\n{out_dbg}\nMONO:\n{out_mono}")


if __name__ == "__main__":
    unittest.main()
