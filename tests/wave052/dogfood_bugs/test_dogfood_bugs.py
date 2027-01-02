"""Regression tests for Kova 0.5.2 dogfooding compiler/stdlib bugs.

Covers:
1. SharedHandle.with_ref forwarding @effects_of(f) into SharedHandle.with:
   - Non-@no_suspend callers must compile cleanly (no spurious E0971 stamped
     onto compiler-generated $eff_sync clones).
   - @no_suspend callers must still be rejected with E0971 (since CoMutex.lock
     cooperatively suspends), without the misleading "(suspending callback)"
     label or a duplicate error on line 1:1.
   - @no_suspend callers using non-blocking try_with_lock must compile cleanly.
2. std/derive/sql_row.kova `sql_scan_leaf` E0713 on non-Copy `SqlValue` enums
   when `scan_value` takes ownership (`move value: SqlValue`).
3. Non-Copy callable environment inside Option[fn] (E0202 diagnostic clarity):
   - Preserves soundness rejection while reporting
     "with a non-Copy environment where `Copy` is required" instead of
     misleading identical or effect-only type mismatches.
   - Copy-environment closures continue to coerce cleanly into
     Option[@pure @no_suspend fn() -> ...].
4. E0713 diagnostic hint and `kova fix` rule for `String`:
   - Suggests `std.text.copy_string(...)` instead of nonexistent `.clone()`.
   - Does not emit a broken `.clone()` autofix for `[]String` indexing.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[3]


def resolve_kova_bin() -> Path:
    env = os.environ.get("KOVA_BIN")
    if env:
        return Path(env)
    return REPO_ROOT / "build" / "kova"


class Dogfood052BugTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        if not (cls.kova.is_file() and os.access(cls.kova, os.X_OK)):
            raise unittest.SkipTest(f"KOVA_BIN not executable: {cls.kova}")
        cls.env = os.environ.copy()
        cls.env["KOVA_STD_DIR"] = str(REPO_ROOT / "std")

    def run_kova(self, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.kova), *args],
            cwd=cwd,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def test_shared_handle_with_ref_normal_caller_passes(self) -> None:
        src = """package repro_with_ref_normal
import std.mem.{SharedHandle}
struct Life { alive: bool }
fn check_alive(h: SharedHandle[Life]) -> bool {
    return h.with_ref[bool](|l: Life| { return l.alive }) ?? false
}
fn main() -> i64 {
    let h = SharedHandle[Life].new(Life { alive: true })
    if check_alive(h) { return 0 }
    return 1
}
"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "main.kova"
            p.write_text(src, encoding="utf-8")
            proc = self.run_kova(["check", str(p)], Path(td))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_shared_handle_with_ref_no_suspend_reports_accurate_e0971(self) -> None:
        src = """package repro_with_ref_e0971
import std.mem.{SharedHandle}
struct Life { alive: bool }
@no_suspend
fn check_alive(h: SharedHandle[Life]) -> bool {
    return h.with_ref[bool](|l: Life| { return l.alive }) ?? false
}
fn main() -> i64 {
    let h = SharedHandle[Life].new(Life { alive: true })
    if check_alive(h) { return 0 }
    return 1
}
"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "main.kova"
            p.write_text(src, encoding="utf-8")
            proc = self.run_kova(["check", str(p)], Path(td))
            out = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("E0971", out)
            self.assertIn("check_alive", out)
            self.assertNotIn("suspending callback", out)
            self.assertNotIn(":1:1: error[E0971]", out)

    def test_eff_sync_with_direct_yield_preserves_may_suspend(self) -> None:
        src = """package repro_eff_sync_direct_yield
@effects_of(cb)
fn yield_then_call(cb: send fn() -> i64) -> i64 {
    yield()
    return cb()
}
@no_suspend
fn bad_caller() -> i64 {
    return yield_then_call(|| { return 42 })
}
fn main() -> i64 { return bad_caller() }
"""
        src_summary = """package repro_eff_sync_direct_yield_summary
@effects_of(cb)
fn yield_then_call(cb: send fn() -> i64) -> i64 {
    yield()
    return cb()
}
fn normal_caller() -> i64 {
    return yield_then_call(|| { return 42 })
}
fn main() -> i64 { return normal_caller() }
"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.kova"
            p.write_text(src, encoding="utf-8")
            proc = self.run_kova(["check", str(p)], Path(td))
            out = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("E0971", out)
            self.assertIn("bad_caller", out)
            self.assertIn("yield()", out)
            self.assertNotIn("suspending callback", out)

            p_sum = Path(td) / "summary.kova"
            p_sum.write_text(src_summary, encoding="utf-8")
            analysis_path = Path(td) / "analysis.json"
            proc_sum = self.run_kova(
                ["check", str(p_sum), f"--emit-analysis={analysis_path}"], Path(td)
            )
            self.assertEqual(proc_sum.returncode, 0, proc_sum.stdout + proc_sum.stderr)
            import json
            data = json.loads(analysis_path.read_text(encoding="utf-8"))
            syms = data.get("symbols", [])
            sync_clones = [
                s for s in syms
                if "yield_then_call" in s.get("link_name", "")
                and "$eff_sync" in s.get("link_name", "")
            ]
            self.assertTrue(
                sync_clones,
                f"expected $eff_sync clone in analysis.json symbols: {[s.get('link_name') for s in syms]}",
            )
            for sc in sync_clones:
                self.assertTrue(
                    sc.get("effects", {}).get("may_suspend") is True,
                    f"expected effects.may_suspend=true on {sc}",
                )
            normal_callers = [
                f for f in data.get("functions", [])
                if f.get("name") == "normal_caller"
            ]
            self.assertEqual(len(normal_callers), 1)
            self.assertTrue(
                normal_callers[0].get("effects", {}).get("may_suspend") is True,
                f"expected effects.may_suspend=true on {normal_callers[0]}",
            )

    def test_shared_handle_try_with_lock_no_suspend_passes(self) -> None:
        src = """package repro_try_with_lock
import std.mem.{SharedHandle}
struct Life { alive: bool }
@no_suspend
fn check_alive(h: SharedHandle[Life]) -> bool {
    return h.try_with_lock[bool](|mut l: Life| { return l.alive }) ?? false
}
fn main() -> i64 {
    let h = SharedHandle[Life].new(Life { alive: true })
    if check_alive(h) { return 0 }
    return 1
}
"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "main.kova"
            p.write_text(src, encoding="utf-8")
            proc = self.run_kova(["check", str(p)], Path(td))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_sql_row_move_scan_value_no_e0713(self) -> None:
        src = """package repro_sqlrow_move
import std.collections.{Vec}
import std.derive.{sql, SqlRow}
pub enum ScanErr {
    IndexOutOfBounds,
    MissingColumn(String),
    AmbiguousColumn(String),
    NullValue,
    TypeMismatch,
    InvalidValue,
}
pub enum SqlValue {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(String),
    Bytes(Vec[u8]),
}
impl i64 {
    pub fn scan_value(move value: SqlValue) -> Result[i64, ScanErr] {
        return match move value {
            SqlValue.Int(n) => Ok(n),
            SqlValue.Null => Err(ScanErr.NullValue),
            _ => Err(ScanErr.TypeMismatch),
        }
    }
}
impl f64 {
    pub fn scan_value(value: SqlValue) -> Result[f64, ScanErr] {
        return match value {
            SqlValue.Float(n) => Ok(n),
            SqlValue.Null => Err(ScanErr.NullValue),
            _ => Err(ScanErr.TypeMismatch),
        }
    }
}
impl bool {
    pub fn scan_value(value: SqlValue) -> Result[bool, ScanErr] {
        return match value {
            SqlValue.Bool(b) => Ok(b),
            SqlValue.Null => Err(ScanErr.NullValue),
            _ => Err(ScanErr.TypeMismatch),
        }
    }
}
impl String {
    pub fn scan_value(move value: SqlValue) -> Result[String, ScanErr] {
        return match move value {
            SqlValue.Text(s) => Ok(move s),
            SqlValue.Null => Err(ScanErr.NullValue),
            _ => Err(ScanErr.TypeMismatch),
        }
    }
}
pub struct Foo { pub v: i64 }
impl Foo {
    pub fn scan_value(move value: SqlValue) -> Result[Foo, ScanErr] {
        return match move value {
            SqlValue.Int(n) => Ok(Foo { v: n }),
            SqlValue.Null => Err(ScanErr.NullValue),
            _ => Err(ScanErr.TypeMismatch),
        }
    }
}
pub struct SqlRowField { pub name: String, pub nullable: bool }
pub trait SqlRow {
    fn column_count(self) -> i64
    @io
    fn column_name(self, index: i64) -> Option[String]
    @io
    fn value_at(self, index: i64) -> Result[SqlValue, ScanErr]
}
pub trait SqlRowModel {
    fn sql_fields(mut fields: Vec[SqlRowField]) -> void
    @io
    fn sql_decode(columns: []i64, read: fn(i64) -> Result[SqlValue, ScanErr]) -> Result[Self, ScanErr]
}
@derive(SqlRow)
pub struct MyRow {
    pub id: i64,
    pub title: String,
    pub foo: Foo,
}
@io
fn main() -> i64 {
    let _r = MyRow.sql_decode([0, 1, 2], |_i: i64| { Ok(SqlValue.Int(1)) })
    return 0
}
"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "main.kova"
            p.write_text(src, encoding="utf-8")
            proc = self.run_kova(["check", str(p)], Path(td))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_option_fn_non_copy_env_reports_copy_mismatch(self) -> None:
        src_inline = """package repro_opt_fn_inline
struct ShaderUniform { name: String, value: i64 }
struct UniformEntry { field: ShaderUniform, rest: Uniforms }
struct Uniforms {
    head: Option[@pure @no_suspend fn() -> UniformEntry] = None,
}
@pure @no_suspend
fn prepend(field: ShaderUniform, rest: Uniforms) -> Uniforms {
    return Uniforms { head: Some(move || UniformEntry { field: field, rest: rest }) }
}
fn main() -> i64 { return 0 }
"""
        src_local = """package repro_opt_fn_local
struct ShaderUniform { name: String, value: i64 }
struct UniformEntry { field: ShaderUniform }
struct Uniforms {
    head: Option[@pure @no_suspend fn() -> UniformEntry] = None,
}
@pure @no_suspend
fn prepend(field: ShaderUniform) -> Uniforms {
    let head_fn: @pure @no_suspend fn() -> UniformEntry = move || UniformEntry { field: field }
    return Uniforms { head: Some(head_fn) }
}
fn main() -> i64 { return 0 }
"""
        src_copy_ok = """package repro_opt_fn_copy_ok
struct UniformEntry { x: i64 }
struct Uniforms {
    head: Option[@pure @no_suspend fn() -> UniformEntry] = None,
}
@pure @no_suspend
fn prepend(x: i64) -> Uniforms {
    return Uniforms { head: Some(move || UniformEntry { x: x }) }
}
fn main() -> i64 {
    let u = prepend(1)
    if let Some(f) = u.head { return f().x - 1 }
    return 1
}
"""
        with tempfile.TemporaryDirectory() as td:
            for name, src in (("inline.kova", src_inline), ("local.kova", src_local)):
                p = Path(td) / name
                p.write_text(src, encoding="utf-8")
                proc = self.run_kova(["check", str(p)], Path(td))
                out = proc.stdout + proc.stderr
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("E0202", out)
                self.assertIn("with a non-Copy environment where `Copy` is required", out)

            p_ok = Path(td) / "copy_ok.kova"
            p_ok.write_text(src_copy_ok, encoding="utf-8")
            proc_ok = self.run_kova(["check", str(p_ok)], Path(td))
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)

    def test_string_e0713_hint_uses_copy_string_not_clone(self) -> None:
        src = """package repro_string_hint
fn idx_str(xs: []String) -> String { return xs[0] }
fn main() -> i64 { return 0 }
"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "main.kova"
            p.write_text(src, encoding="utf-8")
            proc = self.run_kova(["check", str(p)], Path(td))
            out = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("E0713", out)
            self.assertIn("std.text.copy_string", out)
            self.assertNotIn(".clone()", out)

            fix_proc = self.run_kova(["fix", str(p), "--dry-run", "--allow-semantic"], Path(td))
            fix_out = fix_proc.stdout + fix_proc.stderr
            self.assertNotIn(".clone()", fix_out)


if __name__ == "__main__":
    unittest.main()
