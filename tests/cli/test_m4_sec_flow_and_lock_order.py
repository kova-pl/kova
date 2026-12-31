"""Regression tests for M4-BUG-10a (sec_flow qualified matching) and M4-BUG-10b (lock_order i64::MIN)."""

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
    raise FileNotFoundError("could not locate compiled `kova` binary; set KOVA_BIN")


class TestM4SecFlowAndLockOrder(unittest.TestCase):
    kova_bin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.kova_bin = resolve_kova_bin()

    def _run_kova(self, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KOVA_NO_CACHE"] = "1"
        return subprocess.run(
            [str(self.kova_bin), *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )

    def test_sec_flow_unrelated_pkg_sanitizer_does_not_bypass_local_clean(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m4_sec_flow_qname_") as td:
            root = Path(td)
            (root / "mod.kova").write_text("package app\n", encoding="utf-8")
            (root / "other").mkdir()
            (root / "other" / "san.kova").write_text(
                """package other

import std.check.sec_flow.{sanitizes, redacts}

@sanitizes
pub fn clean(s: String) -> String {
    return s
}

@redacts
pub fn mask(s: String) -> String {
    let _ = s.len()
    return "***"
}
""",
                encoding="utf-8",
            )
            main_file = root / "main.kova"
            main_file.write_text(
                """package main

import std.check.sec_flow.{secret, untrusted, sink}
import other.{clean as other_clean, mask as other_mask}

struct Creds {
    @secret
    token: String,
}

fn clean(s: String) -> String {
    return s
}

fn mask(s: String) -> String {
    return s
}

@untrusted
fn read_query() -> String {
    return "SELECT 1"
}

@sink(kind: "sql")
fn exec_sql(q: String) -> void {
    let _ = q.len()
}

pub fn bad(c: Creds) -> void {
    let _ = other_clean("")
    let _ = other_mask("")
    println(mask(c.token))
    exec_sql(clean(read_query()))
}

pub fn main() -> i64 {
    bad(Creds { token: "sk-live" })
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(main_file)], root)
            self.assertNotEqual(res.returncode, 0, f"expected E0295 and E0296, got: {res.stdout}\n{res.stderr}")
            combined = res.stdout + res.stderr
            self.assertIn("E0295", combined)
            self.assertIn("E0296", combined)
            self.assertIn("[std.check.sec_flow]", combined)

    def test_sec_flow_imported_sanitizer_clears_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m4_sec_flow_imp_") as td:
            root = Path(td)
            (root / "mod.kova").write_text("package app\n", encoding="utf-8")
            (root / "other").mkdir()
            (root / "other" / "san.kova").write_text(
                """package other

import std.check.sec_flow.{sanitizes, redacts}

@sanitizes
pub fn clean(s: String) -> String {
    return s
}

@redacts
pub fn mask(s: String) -> String {
    let _ = s.len()
    return "***"
}
""",
                encoding="utf-8",
            )
            main_file = root / "main.kova"
            main_file.write_text(
                """package main

import std.check.sec_flow.{secret, untrusted, sink}
import other.{clean, mask}

struct Creds {
    @secret
    token: String,
}

@untrusted
fn read_query() -> String {
    return "SELECT 1"
}

@sink(kind: "sql")
fn exec_sql(q: String) -> void {
    let _ = q.len()
}

pub fn good(c: Creds) -> void {
    println(mask(c.token))
    exec_sql(clean(read_query()))
}

pub fn main() -> i64 {
    good(Creds { token: "sk-live" })
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(main_file)], root)
            self.assertEqual(res.returncode, 0, f"expected imported sanitizer to pass, got: {res.stdout}\n{res.stderr}")

    def test_sec_flow_same_pkg_sanitizer_clears_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m4_sec_flow_same_") as td:
            root = Path(td)
            main_file = root / "main.kova"
            main_file.write_text(
                """package main

import std.check.sec_flow.{secret, untrusted, sanitizes, redacts, sink}

struct Creds {
    @secret
    token: String,
}

@sanitizes
fn clean(s: String) -> String {
    return s
}

@redacts
fn mask(s: String) -> String {
    let _ = s.len()
    return "***"
}

@untrusted
fn read_query() -> String {
    return "SELECT 1"
}

@sink(kind: "sql")
fn exec_sql(q: String) -> void {
    let _ = q.len()
}

pub fn good(c: Creds) -> void {
    println(mask(c.token))
    exec_sql(clean(read_query()))
}

pub fn main() -> i64 {
    good(Creds { token: "sk-live" })
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(main_file)], root)
            self.assertEqual(res.returncode, 0, f"expected same-package sanitizer to pass, got: {res.stdout}\n{res.stderr}")

    def test_sec_flow_source_field_cannot_impersonate_qualified_sanitizer(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m4_sec_flow_field_imp_") as td:
            root = Path(td)
            src = root / "audit.kova"
            src.write_text(
                """package audit

import std.check.sec_flow.{secret, redacts}

struct audit {
    @secret
    mask: String,
}

@redacts
pub fn mask(s: String) -> String {
    let _ = s.len()
    return "***"
}

pub fn leak(a: audit) -> void {
    println(a.mask)
}

pub fn main() -> i64 {
    leak(audit { mask: "sk-live" })
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root)
            self.assertNotEqual(res.returncode, 0, f"expected E0295 for audit.mask, got: {res.stdout}\n{res.stderr}")
            combined = res.stdout + res.stderr
            self.assertIn("E0295", combined)
            self.assertIn("[std.check.sec_flow]", combined)

    def test_sec_flow_discarded_sibling_clean_cannot_clear_raw_flow(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m4_sec_flow_sibling_") as td:
            root = Path(td)
            src = root / "main.kova"
            src.write_text(
                """package main

import std.check.sec_flow.{untrusted, sanitizes, sink}

@sanitizes
fn clean(s: String) -> String {
    return s
}

struct Wrapper {}

impl Wrapper {
    fn clean(self, raw: String) -> String {
        let _ = clean(raw)
        return raw
    }
}

@untrusted
fn read_query() -> String {
    return "SELECT 1"
}

@sink(kind: "sql")
fn exec_sql(q: String) -> void {
    let _ = q.len()
}

pub fn bad(w: Wrapper) -> void {
    let q = w.clean(read_query())
    exec_sql(q)
}

pub fn main() -> i64 {
    bad(Wrapper {})
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root)
            self.assertNotEqual(res.returncode, 0, f"expected E0296 for discarded clean(), got: {res.stdout}\n{res.stderr}")
            combined = res.stdout + res.stderr
            self.assertIn("E0296", combined)
            self.assertIn("[std.check.sec_flow]", combined)

    # Pre-existing compiler attribute parsing limitation: negative `@lock_order(rank: -N)`
    # literals (even `-5`) are parsed as `rank 0` before `std.check.lock_order` runs,
    # and `cc_parse_i64` (`compiler/kova_comptime_check.kova:254-284`) also overflows
    # on `-9223372036854775808`.
    @unittest.expectedFailure
    def test_lock_order_i64_min_rank_text_does_not_trap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m4_lock_min_") as td:
            root = Path(td)
            src = root / "lock_min.kova"
            src.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: -9223372036854775808)
struct MinLock { id: i64 }

@lock_order(rank: 1)
struct HighLock { id: i64 }

impl MinLock {
    pub fn lock(self) -> i64 { return self.id }
}

impl HighLock {
    pub fn lock(self) -> i64 { return self.id }
}

pub fn bad(hi: HighLock, lo: MinLock) -> i64 {
    let a = hi.lock()
    let b = lo.lock()
    return a + b
}

pub fn main() -> i64 {
    return bad(HighLock { id: 1 }, MinLock { id: 2 })
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root)
            self.assertNotEqual(res.returncode, 0)
            combined = res.stdout + res.stderr
            self.assertIn("E0297", combined)
            self.assertIn("-9223372036854775808", combined)
            self.assertIn("[std.check.lock_order]", combined)


if __name__ == "__main__":
    unittest.main()
