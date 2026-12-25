"""Regression tests for R40 PR-01 generic monomorphization hardening."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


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


class R40MonoHardeningTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.compiler = _resolve_compiler()
        if cls.compiler is None:
            raise unittest.SkipTest("kova compiler binary not found")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="kova-r40-mono-")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()

    def _env(self, cache_root: Path | None = None, **overrides: str) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "KOVA_MONO_MAX_SPECS",
            "KOVA_MONO_MAX_DEPTH",
            "KOVA_CACHE_GC_INTERVAL_SECONDS",
        ):
            env.pop(key, None)
        croot = cache_root or self.work
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_INSTALLED_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KOVA_CACHE_GC_INTERVAL_SECONDS"] = "disabled"
        env["KOVA_GLOBAL_CACHE_DIR"] = str(croot / "global-cache")
        env["KOVA_LOCAL_CACHE_DIR"] = str(croot / "local-cache")
        env.update(overrides)
        return env

    def _build_and_run(
        self,
        source: str | Path,
        *,
        out_name: str = "app",
        extra_flags: tuple[str, ...] = ("--backend=llvm",),
        env_overrides: dict[str, str] | None = None,
    ) -> tuple[Path, str]:
        if isinstance(source, str):
            src_path = self.work / f"{out_name}.kova"
            src_path.write_text(source, encoding="utf-8")
            cwd = self.work
            target = str(src_path)
        else:
            cwd = source
            target = str(source / "main.kova")
        out_bin = self.work / out_name
        cache_dir = self.work / f"cas-{out_name}"
        cmd = [
            str(self.compiler),
            "build",
            target,
            *extra_flags,
            "-o",
            str(out_bin),
            f"--global-cache-dir={cache_dir}",
        ]
        env = self._env(cache_root=cache_dir, **(env_overrides or {}))
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            self.fail(f"build failed ({cmd}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        run = subprocess.run([str(out_bin)], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
        if run.returncode != 0:
            self.fail(f"run failed ({out_bin}):\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}")
        return out_bin, run.stdout.strip()

    def _build_expect_fail(
        self,
        source: str,
        *,
        tag: str,
        env_overrides: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        src_path = self.work / f"{tag}.kova"
        src_path.write_text(source, encoding="utf-8")
        out_bin = self.work / f"{tag}.out"
        cache_dir = self.work / f"cas-{tag}"
        cmd = [
            str(self.compiler),
            "build",
            str(src_path),
            "--backend=llvm",
            "-o",
            str(out_bin),
            f"--global-cache-dir={cache_dir}",
        ]
        env = self._env(cache_root=cache_dir, **(env_overrides or {}))
        proc = subprocess.run(cmd, cwd=self.work, env=env, capture_output=True, text=True, timeout=120)
        return proc.returncode, f"{proc.stdout}\n{proc.stderr}"

    def _nm_defined_symbols(self, binary: Path, needle: str) -> list[str]:
        if not shutil.which("nm"):
            return []
        syms = subprocess.check_output(["nm", str(binary)], text=True, timeout=60)
        out: list[str] = []
        for line in syms.splitlines():
            if needle not in line:
                continue
            parts = line.split()
            if len(parts) >= 3 and parts[1] in ("T", "t", "W", "w"):
                out.append(parts[-1])
        return out

    def test_partial_specialization_receiver_pair_i64_u(self) -> None:
        src = """package main

trait Tag {
    fn tag(self) -> i64
}

impl Tag for bool {
    fn tag(self) -> i64 {
        return if self { 3 } else { 1 }
    }
}

impl Tag for String {
    fn tag(self) -> i64 {
        return self.len()
    }
}

trait Score {
    fn score(self) -> i64
}

struct Pair[A, B] {
    first: A,
    second: B,
}

impl[U: Tag] Score for Pair[i64, U] {
    fn score(self) -> i64 {
        return self.first + self.second.tag() * 100
    }
}

fn dispatch[T: Score](x: T) -> i64 {
    return x.score()
}

fn main() {
    let p_bool = Pair[i64, bool] { first: 11, second: true }
    let p_str = Pair[i64, String] { first: 22, second: "hello" }
    print_i64(dispatch(p_bool) + dispatch(p_str))
}
"""
        _, out = self._build_and_run(src, out_name="partial_pair")
        self.assertEqual(out, "833")

    def test_nested_specialization_receiver_box_option_t(self) -> None:
        src = """package main

trait UnwrapScore {
    fn unwrap_score(self) -> i64
}

struct Box[T] {
    inner: T,
}

impl[T] UnwrapScore for Box[Option[T]] {
    fn unwrap_score(self) -> i64 {
        return match self.inner {
            Some(_) => 42,
            None => 7,
        }
    }
}

fn dispatch[X: UnwrapScore](x: X) -> i64 {
    return x.unwrap_score()
}

fn main() {
    let a = Box[Option[i64]] { inner: Some(99) }
    let b = Box[Option[bool]] { inner: None }
    print_i64(dispatch(a) + dispatch(b))
}
"""
        _, out = self._build_and_run(src, out_name="nested_box_opt")
        self.assertEqual(out, "49")

    def test_reordered_specialization_receiver_pair_b_a(self) -> None:
        src = """package main

trait Tag {
    fn tag(self) -> i64
}

impl Tag for bool {
    fn tag(self) -> i64 {
        return if self { 7 } else { 2 }
    }
}

impl Tag for i64 {
    fn tag(self) -> i64 {
        return self
    }
}

impl Tag for String {
    fn tag(self) -> i64 {
        return self.len()
    }
}

trait PickSecond {
    fn pick(self) -> i64
}

struct Pair[A, B] {
    first: A,
    second: B,
}

impl[A: Tag, B: Tag] PickSecond for Pair[B, A] {
    fn pick(self) -> i64 {
        return self.first.tag() * 100 + self.second.tag()
    }
}

fn dispatch[X: PickSecond](x: X) -> i64 {
    return x.pick()
}

fn main() {
    let p1 = Pair[bool, i64] { first: true, second: 55 }
    let p2 = Pair[String, bool] { first: "kova!", second: false }
    print_i64(dispatch(p1) + dispatch(p2))
}
"""
        _, out = self._build_and_run(src, out_name="reordered_pair")
        self.assertEqual(out, "1257")

    def test_nontrivial_impl_head_with_method_level_generic_param(self) -> None:
        src = """package main

trait Tag {
    fn tag(self) -> i64
}

impl Tag for bool {
    fn tag(self) -> i64 {
        return if self { 4 } else { 1 }
    }
}

impl Tag for String {
    fn tag(self) -> i64 {
        return self.len()
    }
}

struct Pair[A, B] {
    first: A,
    second: B,
}

trait Combine {
    fn combine[V: Tag](self, extra: V) -> i64
}

impl[U: Tag] Combine for Pair[i64, U] {
    fn combine[V: Tag](self, extra: V) -> i64 {
        return self.first + self.second.tag() * 10 + extra.tag() * 100
    }
}

fn run[T: Combine, W: Tag](x: T, w: W) -> i64 {
    return x.combine(w)
}

fn main() {
    let p1 = Pair[i64, bool] { first: 5, second: true }
    let p2 = Pair[i64, String] { first: 3, second: "abc" }
    print_i64(run(p1, "hi") + run(p2, false))
}
"""
        _, out = self._build_and_run(src, out_name="nontrivial_method_generic")
        self.assertEqual(out, "378")

    def test_type_name_normalization_collision_disambiguated(self) -> None:
        src = """package main

struct Option_i64_ {
    v: i64,
}

@inline(never)
fn id[T](x: T) -> T {
    return x
}

fn main() {
    let a = id[Option[i64]](Some(17))
    let b = id[Option_i64_](Option_i64_ { v: 25 })
    let av = match a {
        Some(n) => n,
        None => 0,
    }
    print_i64(av + b.v)
}
"""
        out_bin, out = self._build_and_run(src, out_name="norm_collision")
        self.assertEqual(out, "42")
        if shutil.which("nm"):
            id_syms = self._nm_defined_symbols(out_bin, "id$m$")
            self.assertGreaterEqual(
                len(set(id_syms)),
                2,
                f"expected distinct monomorphized symbols for Option[i64] vs Option_i64_, got {id_syms}",
            )

    def test_cross_package_symbol_consistency_and_same_name_trait_disambiguation(self) -> None:
        proj = self.work / "cross_pkg"
        (proj / "pkg_a").mkdir(parents=True)
        (proj / "pkg_b").mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "cross_pkg_mono" }\n', encoding="utf-8")
        (proj / "pkg_a" / "lib.kova").write_text(
            """package pkg_a

pub trait Score {
    fn score(self) -> i64
}

@inline(never)
pub fn id[T](x: T) -> T {
    return x
}

pub fn call_score[T: Score](x: T) -> i64 {
    return x.score()
}
""",
            encoding="utf-8",
        )
        (proj / "pkg_b" / "lib.kova").write_text(
            """package pkg_b

pub trait Score {
    fn score(self) -> i64
}

pub fn call_score[T: Score](x: T) -> i64 {
    return x.score()
}
""",
            encoding="utf-8",
        )
        (proj / "main.kova").write_text(
            """package main
import pkg_a
import pkg_b

struct Option_i64_ {
    v: i64,
}

struct Wrap[T] {
    val: T,
}

impl[T] pkg_a.Score for Wrap[T] {
    @inline(never)
    fn score(self) -> i64 {
        return 101
    }
}

impl[T] pkg_b.Score for Wrap[T] {
    @inline(never)
    fn score(self) -> i64 {
        return 202
    }
}

fn run_a[T: pkg_a.Score](x: T) -> i64 {
    return x.score()
}

fn run_b[T: pkg_b.Score](x: T) -> i64 {
    return x.score()
}

fn main() {
    let a = pkg_a.id[Option[i64]](Some(17))
    let b = pkg_a.id[Option_i64_](Option_i64_ { v: 25 })
    let av = match a {
        Some(n) => n,
        None => 0,
    }
    let w = Wrap[i64] { val: 9 }
    let sa = run_a(w)
    let sb = run_b(w)
    print_i64(av + b.v + sa + sb)
}
""",
            encoding="utf-8",
        )
        out_bin, out = self._build_and_run(proj, out_name="cross_pkg_disambig")
        self.assertEqual(out, "345")
        if shutil.which("nm"):
            id_syms = self._nm_defined_symbols(out_bin, "id$m$")
            self.assertGreaterEqual(
                len(set(id_syms)),
                2,
                f"expected distinct cross-package id symbols for Option[i64] vs Option_i64_, got {id_syms}",
            )
            score_syms = self._nm_defined_symbols(out_bin, ".score$m$")
            self.assertGreaterEqual(
                len(set(score_syms)),
                2,
                f"expected distinct symbols for pkg_a.Score vs pkg_b.Score, got {score_syms}",
            )

    def test_compound_closure_type_collision_disambiguated(self) -> None:
        src = """package main

struct Box[T] {
    inner: T,
}

struct Box_Option[T] {
    inner: T,
}

fn make_box[T](x: T) -> Box[T] {
    return Box[T] { inner: x }
}

fn make_box_opt[T](x: T) -> Box_Option[T] {
    return Box_Option[T] { inner: x }
}

@inline(never)
fn keep[T](x: T) -> T {
    return x
}

fn main() {
    let base: i64 = 10
    let f = |x: i64| -> i64 { return x + base }
    let a = keep(make_box(Some(f)))
    let b = keep(make_box_opt(f))
    let av = match a.inner {
        Some(cb) => cb(5),
        None => 0,
    }
    let bv = (b.inner)(7)
    print_i64(av + bv)
}
"""
        out_bin, out = self._build_and_run(src, out_name="closure_compound_collision")
        self.assertEqual(out, "32")
        if shutil.which("nm"):
            keep_syms = self._nm_defined_symbols(out_bin, "keep$m$")
            self.assertGreaterEqual(
                len(set(keep_syms)),
                2,
                f"expected distinct symbols for Box[Option[closure]] vs Box_Option[closure], got {keep_syms}",
            )

    def test_generic_try_from_conversion_inside_generic_fn(self) -> None:
        src = """package main

trait From[T] {
    fn from(value: T) -> Self
}

trait ErrCode {
    fn code(self) -> i64
}

struct ErrA {
    v: i64,
}

struct ErrB {
    v: i64,
}

struct WrapErr[E] {
    inner: E,
}

struct AnyError {
    code: i64,
}

impl ErrCode for ErrA {
    fn code(self) -> i64 {
        return self.v + 10
    }
}

impl ErrCode for ErrB {
    fn code(self) -> i64 {
        return self.v * 2
    }
}

impl[E: ErrCode] ErrCode for WrapErr[E] {
    fn code(self) -> i64 {
        return self.inner.code()
    }
}

impl[T: ErrCode] From[T] for AnyError {
    fn from(value: T) -> AnyError {
        return AnyError { code: value.code() }
    }
}

fn propagate[E: ErrCode](r: Result[i64, WrapErr[E]]) -> Result[i64, AnyError] {
    let v = r?
    return Ok(v + 1)
}

fn score_result(r: Result[i64, AnyError]) -> i64 {
    return match r {
        Ok(v) => v,
        Err(e) => e.code,
    }
}

fn main() {
    let r1 = propagate[ErrA](Ok(40))
    let r2 = propagate[ErrA](Err(WrapErr[ErrA] { inner: ErrA { v: 5 } }))
    let r3 = propagate[ErrB](Err(WrapErr[ErrB] { inner: ErrB { v: 12 } }))
    print_i64(score_result(r1) + score_result(r2) + score_result(r3))
}
"""
        _, out = self._build_and_run(src, out_name="generic_try_from")
        self.assertEqual(out, "80")

    def test_recursive_bomb_hits_depth_limit_with_compile_error(self) -> None:
        src = """package main

fn bomb[T](x: T) -> i64 {
    return bomb[Option[T]](Some(x))
}

fn main() {
    print_i64(bomb[i64](1))
}
"""
        rc, output = self._build_expect_fail(src, tag="recursive_bomb")
        self.assertNotEqual(rc, 0, f"expected compile error for recursive bomb[T], got success:\n{output}")
        self.assertIn("E0202", output)
        self.assertIn("depth limit", output.lower())
        self.assertNotIn("trap", output.lower())
        self.assertNotIn("segmentation fault", output.lower())

    def test_max_specs_limit_emits_compile_error_without_unrewritten_generic_call(self) -> None:
        src = """package main

struct S0 { v: i64 }
struct S1 { v: i64 }
struct S2 { v: i64 }
struct S3 { v: i64 }
struct S4 { v: i64 }
struct S5 { v: i64 }

fn id[T](x: T) -> T {
    return x
}

fn main() {
    let a = id[S0](S0 { v: 1 })
    let b = id[S1](S1 { v: 2 })
    let c = id[S2](S2 { v: 3 })
    let d = id[S3](S3 { v: 4 })
    let e = id[S4](S4 { v: 5 })
    let f = id[S5](S5 { v: 6 })
    let a2 = id[S0](S0 { v: 7 })
    print_i64(a.v + b.v + c.v + d.v + e.v + f.v + a2.v)
}
"""
        rc, output = self._build_expect_fail(
            src,
            tag="max_specs_overflow",
            env_overrides={"KOVA_MONO_MAX_SPECS": "3"},
        )
        self.assertNotEqual(rc, 0, f"expected compile error when exceeding max_specs, got success:\n{output}")
        self.assertIn("E0202", output)
        self.assertIn("specialization limit", output.lower())
        self.assertNotIn("trap", output.lower())
        self.assertNotIn("segmentation fault", output.lower())
        self.assertNotIn("undefined symbol", output.lower())


if __name__ == "__main__":
    unittest.main()
