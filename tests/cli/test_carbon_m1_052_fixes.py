"""Regression tests for 0.5.2 Carbon M1 frontend/type/comptime/derive fixes.

Covers:
  - M1-BUG-7: cross-package HIR_EXPR_FIELD_PROJ / HIR_EXPR_FIELD_COMPOSE remapping,
    local `field_proj_id` backfill, and bottom-up HIR_EXPR_CLOSURE cloning.
  - M1-BUG-8: CTFE `ct_unsigned(u128)` + rejection of 128-bit integer ops and
    subslice expressions (`arr[lo..hi]`).
  - M1-BUG-9: `@comptime_check` VM guards for division/remainder by 0 and
    `i64::MIN / -1` / `i64::MIN % -1` aborting with `CC_FLOW_ABORT`.
  - M1-BUG-10: `@derive(PartialEq, Eq, PartialOrd, Ord, Hash)` skipping `@ghost`
    fields in member requirements, origin recording, and Hash length header.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN", "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for candidate in (
        ROOT / "build" / "kova",
        ROOT / "build" / "linux-x64-release" / "kova",
        ROOT / "build" / "macos-arm64-release" / "kova",
    ):
        if candidate.is_file():
            return candidate
    found = shutil.which("kova")
    if found:
        return Path(found)
    raise FileNotFoundError("could not locate compiled `kova` binary; set KOVA_BIN or build build/kova")


class TestCarbonM1052Fixes(unittest.TestCase):
    kova_bin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.kova_bin = resolve_kova_bin()

    def _run_kova(self, args: list[str], cwd: Path, timeout: int = 90) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        return subprocess.run(
            [str(self.kova_bin), *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def test_m1_bug7_xpkg_field_proj_compose_and_nested_closure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m1_bug7_") as td:
            root = Path(td)
            lib_dir = root / "libx"
            lib_dir.mkdir()
            (lib_dir / "libx.kova").write_text(
                """package libx

pub struct Inner { pub val: i64 }
pub struct Outer { pub inner: Inner }

pub fn get_val[T](o: Outer, tag: T) -> i64 {
    let f_inner = field(Outer.inner)
    let f_val = field(Inner.val)
    let f_comp = f_inner.compose(f_val)
    let outer_cl = |base: i64| -> i64 {
        let inner_cl = |delta: i64| -> i64 { return base + delta }
        return inner_cl(f_comp.get(o))
    }
    let _ = tag
    return outer_cl(10)
}

pub fn capture_and_return_closure[T](seed: i64, tag: T) -> i64 {
    let captured = |x: i64| -> i64 { return x + seed }
    let make = |bonus: i64| {
        return |y: i64| -> i64 { return captured(y) + bonus }
    }
    let _ = tag
    let f = make(5)
    return f(7)
}
""",
                encoding="utf-8",
            )
            main_src = root / "main.kova"
            main_src.write_text(
                """package main
import libx.{Inner, Outer, get_val, capture_and_return_closure}

fn main() {
    let o = Outer { inner: Inner { val: 32 } }
    assert_eq(get_val[i64](o, 0), 42)
    assert_eq(capture_and_return_closure[i64](30, 0), 42)
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["run", str(main_src)], root)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_m1_bug8_const_i128_u128_and_subslice_rejected(self) -> None:
        cases = (
            (
                "case_a",
                "const fn f() -> bool { return 1i128 < 2i128 }\nconst BAD: bool = f()\nfn main() {}",
                "unsupported 128-bit integer operation in const evaluation",
            ),
            (
                "case_b",
                "const fn f() -> u128 { return 1u128 + 2u128 }\nconst BAD: u128 = f()\nfn main() {}",
                "unsupported 128-bit integer operation in const evaluation",
            ),
            (
                "case_c",
                "const fn f() -> i64 { let a: [3]i64 = [1, 2, 3]; let s = a[0..2]; return s.len() }\nconst BAD: i64 = f()\nfn main() {}",
                "subslice expressions are not supported in const evaluation",
            ),
        )
        with tempfile.TemporaryDirectory(prefix="m1_bug8_") as td:
            root = Path(td)
            for name, code, needle in cases:
                with self.subTest(case=name):
                    src = root / f"{name}.kova"
                    src.write_text(code, encoding="utf-8")
                    res = self._run_kova(["check", str(src)], root)
                    self.assertNotEqual(res.returncode, 0, f"{name} unexpectedly succeeded:\n{res.stdout}{res.stderr}")
                    self.assertIn(needle, (res.stdout + res.stderr).lower(), res.stdout + res.stderr)

    def test_m1_bug9_comptime_check_div_rem_guards(self) -> None:
        cases = (
            ("div_zero", "let _v: i64 = 10 / zero", "division by zero"),
            ("rem_zero", "let _v: i64 = 10 % zero", "division by zero"),
            ("div_overflow", "let _v: i64 = i64_min / neg_one", "integer overflow"),
            ("rem_overflow", "let _v: i64 = i64_min % neg_one", "integer overflow"),
            ("div_eq_zero", "let mut v: i64 = 10\n    v /= zero", "division by zero"),
            ("rem_eq_zero", "let mut v: i64 = 10\n    v %= zero", "division by zero"),
            ("div_eq_overflow", "let mut v: i64 = i64_min\n    v /= neg_one", "integer overflow"),
            ("rem_eq_overflow", "let mut v: i64 = i64_min\n    v %= neg_one", "integer overflow"),
            ("neg_overflow", "let _v: i64 = -i64_min", "integer negation overflow"),
        )
        with tempfile.TemporaryDirectory(prefix="m1_bug9_") as td:
            root = Path(td)
            for name, stmt, needle in cases:
                with self.subTest(case=name):
                    src = root / f"{name}.kova"
                    src.write_text(
                        f"""package main
import std.meta.analysis.{{AnalysisCtx}}
import std.collections.vec.{{Vec}}

@annotation(targets: [.fn])
pub struct tagged {{}}

@comptime_check(id: "app.arith_{name}", on: ["tagged"])
@pure
@no_io
pub fn check_arith(ctx: AnalysisCtx) -> void {{
    let zero: i64 = 0
    let neg_one: i64 = -1
    let i64_min: i64 = -9223372036854775807 - 1
    {stmt}
    let items = ctx.items_with_attr("tagged")
    ctx.report_error(items[0].span, "E0298", "should have aborted", Vec[String].new())
}}

@tagged
fn main() {{}}
""",
                        encoding="utf-8",
                    )
                    res = self._run_kova(["check", str(src)], root)
                    self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                    out = res.stdout + res.stderr
                    self.assertIn(needle, out.lower(), out)
                    self.assertNotIn("should have aborted", out, out)

            radix_src = root / "radix_div_ok.kova"
            radix_src.write_text(
                """package main
import std.meta.analysis.{AnalysisCtx}
import std.collections.vec.{Vec}

@annotation(targets: [.fn])
pub struct tagged {}

@comptime_check(id: "app.radix_div_ok", on: ["tagged"])
@pure
@no_io
pub fn check_radix(ctx: AnalysisCtx) -> void {
    let a: i64 = 16 / 0x10
    let b: i64 = 10 / 0b10
    let c: i64 = 16 / 0o10
    let mut d: i64 = 0x20
    d /= 0x10
    let mut e: i64 = 0x13
    e %= 0b100
    if a != 1 || b != 5 || c != 2 || d != 2 || e != 3 {
        let items = ctx.items_with_attr("tagged")
        ctx.report_error(items[0].span, "E0298", "radix arithmetic mismatch", Vec[String].new())
    }
}

@tagged
fn main() {}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(radix_src)], root)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_m1_bug10_derive_relations_skip_ghost_fields(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m1_bug10_") as td:
            root = Path(td)
            src = root / "ghost_derive.kova"
            src.write_text(
                """package main
import std.hash.{Hash, Hasher}

struct RecordingHasher {
    bytes: [64]u8,
    len: i64,
}

impl Hasher for RecordingHasher {
    pub fn finish(self) -> u64 { return builtin.lossy_to[u64](self.len) }
    pub fn write(mut self, bytes: []u8) -> void {
        for i in 0..bytes.len() {
            self.bytes[self.len] = bytes[i]
            self.len += 1
        }
    }
    pub fn write_u64(mut self, value: u64) -> void {
        for i in 0..8 {
            self.bytes[self.len] = builtin.truncate[u8]((value >> (i * 8)) & 255u64)
            self.len += 1
        }
    }
}

struct OpaqueToken { raw: i64 }

@derive(PartialEq, Eq, PartialOrd, Ord, Hash)
struct WithGhost {
    @ghost trace: OpaqueToken,
    pub a: i64,
    @ghost meta: i64,
    pub b: i64,
}

@derive(PartialEq, Eq, PartialOrd, Ord, Hash)
struct Plain {
    pub a: i64,
    pub b: i64,
}

fn recorder() -> RecordingHasher {
    return RecordingHasher { bytes: [0u8; 64], len: 0 }
}

fn main() {
    let x = WithGhost { trace: OpaqueToken { raw: 1 }, a: 7, meta: 99, b: 11 }
    let y = WithGhost { trace: OpaqueToken { raw: 2 }, a: 7, meta: 100, b: 11 }
    let z = WithGhost { trace: OpaqueToken { raw: 1 }, a: 7, meta: 99, b: 12 }
    assert(x == y)
    assert(x != z)
    assert(x < z)
    let mut h1 = recorder()
    let mut h2 = recorder()
    x.hash_into(mut h1)
    Plain { a: 7, b: 11 }.hash_into(mut h2)
    assert_eq(h1.len, h2.len)
    for i in 0..h1.len {
        assert_eq(h1.bytes[i], h2.bytes[i])
    }
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["run", str(src)], root)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
