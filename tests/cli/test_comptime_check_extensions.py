"""End-to-end tests for RFC-0029 v2 (@comptime_check read-only compiler sidecar & std.check.*)."""

from __future__ import annotations

import hashlib
import json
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


class TestComptimeCheckExtensions(unittest.TestCase):
    kova_bin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.kova_bin = resolve_kova_bin()

    def _run_kova(
        self,
        args: list[str],
        cwd: Path,
        extra_env: dict[str, str] | None = None,
        timeout: int = 90,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(self.kova_bin), *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    # ── 1. Custom zero-compiler-change @comptime_check (@gdpr_pii) ────────────

    def test_custom_gdpr_pii_checker_and_allow_exemption(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_gdpr_") as td:
            root = Path(td)
            bad_src = root / "gdpr_bad.kova"
            bad_src.write_text(
                """package main

import std.collections.vec.{Vec}
import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.field, .struct])
pub struct gdpr_pii {}

@comptime_check(id: "app.gdpr_pii", on: ["gdpr_pii"])
@pure
@no_io
pub fn check_gdpr_pii(ctx: AnalysisCtx) -> void {
    let flows = ctx.value_flows_to_calls("gdpr_pii")
    let mut i: i64 = 0
    while i < flows.len() {
        let f = flows.index_get(i)
        if f.sink_fn_name == "println" || f.sink_fn_name == "export_analytics" {
            let mut notes = Vec[String].new()
            notes.push("gdpr_pii sink: " + f.sink_fn_name)
            ctx.report_error(
                f.span,
                "E0298",
                "GDPR PII `" + f.source_name + "` cannot flow to `" + f.sink_fn_name + "`",
                notes
            )
        }
        i += 1
    }
}

struct Customer {
    @gdpr_pii
    email: String,
}

fn export_analytics(s: String) -> void {
    let _ = s.len()
}

pub fn leak_email(c: Customer) -> void {
    let addr = c.email
    export_analytics(addr)
}

@allow("app.gdpr_pii")
pub fn audited_email(c: Customer) -> void {
    export_analytics(c.email)
}

pub fn main() -> i64 {
    let c = Customer { email: "user@example.com" }
    leak_email(c)
    audited_email(c)
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(bad_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0, f"expected E0298 error, got stdout={res.stdout} stderr={res.stderr}")
            combined = res.stdout + res.stderr
            self.assertIn("E0298", combined)
            self.assertIn("[app.gdpr_pii]", combined)
            self.assertIn("Customer.email", combined)
            self.assertIn("export_analytics", combined)

            # Removing the un-allowed leak leaves only the @allow("app.gdpr_pii") function -> must pass.
            ok_src = root / "gdpr_ok.kova"
            ok_src.write_text(
                bad_src.read_text(encoding="utf-8").replace(
                    "    export_analytics(addr)",
                    "    let _ = addr.len()",
                ),
                encoding="utf-8",
            )
            res_ok = self._run_kova(["check", str(ok_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(res_ok.returncode, 0, f"expected @allow to suppress custom checker: {res_ok.stderr}")

    # ── 2. G2 Sandbox Guardrails (missing @no_io, I/O call, infinite loop) ───

    def test_g2_guardrail_rejects_missing_no_io(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_g2_noio_") as td:
            root = Path(td)
            src = root / "missing_no_io.kova"
            src.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct tagged {}

@comptime_check(id: "app.bad_sandbox", on: ["tagged"])
@pure
pub fn bad_checker(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("tagged").len()
}

@tagged
pub fn target() -> i64 { return 1 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0)
            combined = res.stdout + res.stderr
            self.assertIn("E0298", combined)
            self.assertIn("@no_io", combined)

    def test_g2_guardrail_rejects_io_inside_checker(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_g2_io_") as td:
            root = Path(td)
            src = root / "io_in_checker.kova"
            src.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct tagged {}

@comptime_check(id: "app.io_checker", on: ["tagged"])
@pure
@no_io
pub fn io_checker(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("tagged").len()
    println("forbidden io")
}

@tagged
pub fn target() -> i64 { return 1 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0)
            combined = res.stdout + res.stderr
            self.assertIn("E0298", combined)
            self.assertIn("println", combined)

    def test_g2_guardrail_halts_infinite_loop_budget_timeout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_g2_loop_") as td:
            root = Path(td)
            src = root / "loop_checker.kova"
            src.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct spin_tag {}

@comptime_check(id: "app.spin_checker", on: ["spin_tag"], budget: 200)
@pure
@no_io
pub fn spin_checker(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("spin_tag").len()
    let mut i: i64 = 0
    while true {
        i += 1
    }
}

@spin_tag
pub fn target() -> i64 { return 0 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"}, timeout=30)
            self.assertNotEqual(res.returncode, 0)
            combined = res.stdout + res.stderr
            self.assertIn("E0298", combined)
            self.assertIn("budget", combined)
            self.assertIn("[app.spin_checker]", combined)

    # ── 3. G3 Narrow Facade & G4 Explicit Activation & G6 Strictly Additive ──

    def test_g3_narrow_facade_exposes_no_internal_hir_types(self) -> None:
        analysis_src = (ROOT / "std" / "meta" / "analysis.kova").read_text(encoding="utf-8")
        for forbidden in ("TypedHir", "HirExpr", "HirStmt", "HirBlock", "AstArena", "HirFunc"):
            self.assertNotIn(forbidden, analysis_src)
        for required in (
            "items_with_attr",
            "attr_args",
            "package_imports",
            "callees",
            "call_graph_sccs",
            "fn_effects",
            "value_flows_to_calls",
            "lock_acquisitions",
            "report_error",
            "report_warn",
        ):
            self.assertIn(f"pub fn {required}(", analysis_src)

    def test_g4_explicit_activation_blocks_silent_thirdparty_pollution(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_g4_") as td:
            root = Path(td)
            src = root / "explicit_activation.kova"
            src.write_text(
                """package main

import std.collections.vec.{Vec}
import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct never_used_attr {}

@comptime_check(id: "thirdparty.noisy", on: ["never_used_attr"])
@pure
@no_io
pub fn noisy_checker(ctx: AnalysisCtx) -> void {
    let items = ctx.items_with_attr("*")
    if items.len() > 0 {
        let mut notes = Vec[String].new()
        notes.push("noisy activation")
        ctx.report_error(items.index_get(0).span, "E0298", "noisy checker fired", notes)
    }
}

pub fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            # Without applying @never_used_attr and without kova.toml [checks], must NOT fire.
            res_silent = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(res_silent.returncode, 0, f"G4 violated: checker fired silently: {res_silent.stderr}")

            # With explicit kova.toml [checks], MUST activate and fire.
            (root / "kova.toml").write_text(
                '[checks]\nenable = ["thirdparty.noisy"]\n',
                encoding="utf-8",
            )
            res_enabled = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res_enabled.returncode, 0)
            combined = res_enabled.stdout + res_enabled.stderr
            self.assertIn("[thirdparty.noisy]", combined)
            self.assertIn("noisy checker fired", combined)

    def test_g6_strictly_additive_cannot_bypass_core_type_check(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_g6_") as td:
            root = Path(td)
            src = root / "g6_additive.kova"
            src.write_text(
                """package main

@allow("std.check.sec_flow")
pub fn broken() -> i64 {
    let x: i64 = "not_an_int"
    return x
}

pub fn main() -> i64 { return broken() }
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("E0202", res.stdout + res.stderr)

    # ── 4. Official Pure-Kova Libraries: sec_flow, lock_order, layer ─────────

    def test_std_check_sec_flow_secret_and_untrusted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_secflow_") as td:
            root = Path(td)
            bad = root / "sec_bad.kova"
            bad.write_text(
                """package main

import std.check.sec_flow.{secret, untrusted, redacts, declassifies, sanitizes, sink}

struct Creds {
    @secret
    api_key: String,
}

@untrusted
fn read_user_query() -> String {
    return "SELECT 1"
}

@sink(kind: "sql")
fn exec_sql(q: String) -> void {
    let _ = q.len()
}

pub fn bad_handler(c: Creds) -> void {
    let k = c.api_key
    println(k)
    let q = read_user_query()
    exec_sql(q)
}

pub fn main() -> i64 {
    bad_handler(Creds { api_key: "sk-live" })
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(bad)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0)
            combined = res.stdout + res.stderr
            self.assertIn("E0295", combined)
            self.assertIn("E0296", combined)
            self.assertIn("[std.check.sec_flow]", combined)
            self.assertIn("flow chain:", combined)

            # Positive path: @redacts, @declassifies, @sanitizes all clear the diagnostics.
            good = root / "sec_good.kova"
            good.write_text(
                """package main

import std.check.sec_flow.{secret, untrusted, redacts, declassifies, sanitizes, sink}

struct Creds {
    @secret
    api_key: String,
}

@redacts
fn mask_secret(s: String) -> String {
    let _ = s.len()
    return "***"
}

@declassifies
fn extract_prefix(s: String) -> String {
    let _ = s.len()
    return "sk-"
}

@sanitizes
fn clean_sql(s: String) -> String {
    return s
}

@untrusted
fn read_user_query() -> String {
    return "SELECT 1"
}

@sink(kind: "sql")
fn exec_sql(q: String) -> void {
    let _ = q.len()
}

pub fn good_handler(c: Creds) -> void {
    let safe1 = mask_secret(c.api_key)
    println(safe1)
    let safe2 = extract_prefix(c.api_key)
    println(safe2)
    let q = clean_sql(read_user_query())
    exec_sql(q)
}

pub fn main() -> i64 {
    good_handler(Creds { api_key: "sk-live" })
    return 0
}
""",
                encoding="utf-8",
            )
            res_ok = self._run_kova(["check", str(good)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(res_ok.returncode, 0, f"expected clean sec_flow pass, got: {res_ok.stderr}")

    def test_std_check_lock_order_cross_fn_and_scc_cycle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_lock_") as td:
            root = Path(td)
            bad = root / "lock_bad.kova"
            bad.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 1)
struct DbLock { id: i64 }

@lock_order(rank: 2)
struct CacheLock { id: i64 }

impl DbLock {
    pub fn lock(self) -> i64 { return self.id }
}

impl CacheLock {
    pub fn lock(self) -> i64 { return self.id }
}

fn inner_take_db(db: DbLock) -> i64 {
    return db.lock()
}

fn outer_inverted(cache: CacheLock, db: DbLock) -> i64 {
    let a = cache.lock()
    let b = inner_take_db(db)
    return a + b
}

fn cycle_a(db: DbLock, depth: i64) -> i64 {
    let v = db.lock()
    if depth <= 0 { return v }
    return cycle_b(db, depth - 1)
}

fn cycle_b(db: DbLock, depth: i64) -> i64 {
    return cycle_a(db, depth - 1)
}

pub fn main() -> i64 {
    let db = DbLock { id: 1 }
    let cache = CacheLock { id: 2 }
    return outer_inverted(cache, db) + cycle_a(db, 1)
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(bad)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0)
            combined = res.stdout + res.stderr
            self.assertIn("E0297", combined)
            self.assertIn("[std.check.lock_order]", combined)
            self.assertIn("outer_inverted -> inner_take_db", combined)
            self.assertIn("deadlock SCC cycle:", combined)

            # Positive path: strictly ascending rank 1 -> rank 2, acyclic.
            good = root / "lock_good.kova"
            good.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 1)
struct DbLock { id: i64 }

@lock_order(rank: 2)
struct CacheLock { id: i64 }

impl DbLock {
    pub fn lock(self) -> i64 { return self.id }
}

impl CacheLock {
    pub fn lock(self) -> i64 { return self.id }
}

fn take_cache(cache: CacheLock) -> i64 {
    return cache.lock()
}

pub fn ordered(db: DbLock, cache: CacheLock) -> i64 {
    let a = db.lock()
    let b = take_cache(cache)
    return a + b
}

pub fn main() -> i64 {
    return ordered(DbLock { id: 1 }, CacheLock { id: 2 })
}
""",
                encoding="utf-8",
            )
            res_ok = self._run_kova(["check", str(good)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(res_ok.returncode, 0, f"expected ascending lock order to pass: {res_ok.stderr}")

    def test_std_check_layer_imports_and_forbid_effect(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_layer_") as td:
            root = Path(td)
            (root / "mod.kova").write_text("package app\n", encoding="utf-8")
            (root / "infra").mkdir()
            (root / "domain").mkdir()
            (root / "infra" / "db.kova").write_text(
                """@layer("infra")
package infra

import std.check.layer.{layer}

pub fn query_db() -> i64 { return 42 }
""",
                encoding="utf-8",
            )
            (root / "domain" / "order.kova").write_text(
                """@layer("domain")
package domain

import std.check.layer.{layer, forbid_effect}
import infra.{query_db}

@forbid_effect(effects: "io")
pub fn compute_total() -> i64 {
    println("illegal io in domain")
    return query_db()
}
""",
                encoding="utf-8",
            )
            main_file = root / "main.kova"
            main_file.write_text(
                """package main

import domain.{compute_total}

pub fn main() -> i64 { return compute_total() }
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(main_file)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0)
            combined = res.stdout + res.stderr
            self.assertIn("E0298", combined)
            self.assertIn("[std.check.layer]", combined)
            self.assertIn("illegal layer import", combined)
            self.assertIn("forbidden effect `io`", combined)

    # ── 5. G7 Tier-2 Phase Separation & Byte-Equivalent Codegen Artifacts ─────

    def test_g7_tier2_isolation_and_byte_equivalent_binary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_g7_") as td:
            root = Path(td)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            src = root / "app.kova"

            code_v1 = """package main

import std.check.sec_flow.{secret}
import std.check.lock_order.{lock_order}

@lock_order(rank: 2)
struct Ledger {
    @secret
    token: String,
}

@allow("std.check.sec_flow")
pub fn show(l: Ledger) -> i64 {
    println(l.token)
    return l.token.len()
}

pub fn main() -> i64 {
    return show(Ledger { token: "ok" })
}
"""
            # Variant 2: change @lock_order rank and remove @allow (would FAIL `kova check`,
            # yet `kova build` MUST skip Tier-2 sidecar execution AND emit byte-identical
            # CBPIR, LLVM IR, and native object code; full consumer-based cache isolation is
            # tracked separately in KOV-1820).
            code_v2 = """package main

import std.check.sec_flow.{secret}
import std.check.lock_order.{lock_order}

@lock_order(rank: 99)
struct Ledger {
    @secret
    token: String,
}

// @allow removed (preserve line numbers for debug .debug_line determinism)
pub fn show(l: Ledger) -> i64 {
    println(l.token)
    return l.token.len()
}

pub fn main() -> i64 {
    return show(Ledger { token: "ok" })
}
"""
            exe_suffix = ".exe" if os.name == "nt" else ""
            src.write_text(code_v1, encoding="utf-8")
            cbpir1 = root / "out1.cbpir"
            obj1 = root / "out1.o"
            bin1 = root / f"out1{exe_suffix}"
            b1 = self._run_kova(
                [
                    "build",
                    "--global-cache-dir",
                    str(cache_dir),
                    "--emit-cbpir",
                    str(cbpir1),
                    f"--keep-obj={obj1}",
                    str(src),
                    "-o",
                    str(bin1),
                ],
                root,
                {"KOVA_NO_CACHE": "1"},
            )
            self.assertEqual(b1.returncode, 0, f"build v1 failed: {b1.stderr}")
            ll1 = self._run_kova(["build", "--emit-llvm", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(ll1.returncode, 0, f"emit-llvm v1 failed: {ll1.stderr}")

            # Now switch to v2: `kova check` MUST fail with E0295, but `kova build` MUST succeed (Tier-2 skipped).
            src.write_text(code_v2, encoding="utf-8")
            chk2 = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(chk2.returncode, 0, "expected kova check to catch E0295 on v2")
            self.assertIn("E0295", chk2.stdout + chk2.stderr)

            cbpir2 = root / "out2.cbpir"
            obj2 = root / "out2.o"
            bin2 = root / f"out2{exe_suffix}"
            b2 = self._run_kova(
                [
                    "build",
                    "--global-cache-dir",
                    str(cache_dir),
                    "--emit-cbpir",
                    str(cbpir2),
                    f"--keep-obj={obj2}",
                    str(src),
                    "-o",
                    str(bin2),
                ],
                root,
                {"KOVA_NO_CACHE": "1"},
            )
            self.assertEqual(b2.returncode, 0, f"G7 violated: kova build should skip Tier-2 checker: {b2.stderr}")
            ll2 = self._run_kova(["build", "--emit-llvm", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(ll2.returncode, 0, f"emit-llvm v2 failed: {ll2.stderr}")

            self.assertEqual(
                hashlib.sha256(cbpir1.read_bytes()).hexdigest(),
                hashlib.sha256(cbpir2.read_bytes()).hexdigest(),
                "G1/G7 violated: modifying @lock_order/@allow annotations changed CBPIR artifact bytes",
            )
            self.assertEqual(
                hashlib.sha256(ll1.stdout.encode("utf-8")).hexdigest(),
                hashlib.sha256(ll2.stdout.encode("utf-8")).hexdigest(),
                "G1/G7 violated: modifying @lock_order/@allow annotations changed emitted LLVM IR",
            )
            self.assertEqual(
                hashlib.sha256(obj1.read_bytes()).hexdigest(),
                hashlib.sha256(obj2.read_bytes()).hexdigest(),
                "G1/G7 violated: modifying @lock_order/@allow annotations changed compiled object bytes",
            )
            bytes1 = bin1.read_bytes()
            self.assertNotIn(b"std.check.sec_flow", bytes1)
            self.assertNotIn(b"std.check.lock_order", bytes1)
            self.assertNotIn(b"check_sec_flow", bytes1)
            self.assertNotIn(b"check_lock_order", bytes1)

    # ── 6. Regression: rfc6_p1_sensitive_anchors.kova ─────────────────────────

    def test_regression_rfc6_p1_sensitive_anchors(self) -> None:
        target = ROOT / "tests" / "stage1_conformance" / "rfc6_p1_sensitive_anchors.kova"
        self.assertTrue(target.is_file(), f"missing regression anchor: {target}")
        res = self._run_kova(["check", str(target)], ROOT, {"KOVA_NO_CACHE": "1"})
        self.assertEqual(res.returncode, 0, f"rfc6_p1_sensitive_anchors regression failed: {res.stderr}")


    # ── 7. B1: @no_io RFC-0026 effect enforcement on fn and trait/impl ────────

    def test_b1_no_io_effect_enforced_on_fn_and_trait_impl(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_b1_") as td:
            root = Path(td)
            bad_no_io = root / "bad_no_io.kova"
            bad_no_io.write_text(
                """package main

@no_io
pub fn pure_calc() -> i64 {
    println("forbidden io")
    return 1
}

pub fn main() -> i64 {
    return pure_calc()
}
""",
                encoding="utf-8",
            )
            res_bad = self._run_kova(["check", str(bad_no_io)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res_bad.returncode, 0, "B1 regression: @no_io must reject println I/O")

            good_trait = root / "good_trait_no_io.kova"
            good_trait.write_text(
                """package main

@no_io
trait PureEval {
    fn eval(self) -> i64
}

struct Val {
    x: i64,
}

@no_io
impl PureEval for Val {
    fn eval(self) -> i64 {
        return self.x + 1
    }
}

pub fn main() -> i64 {
    let v = Val { x: 41 }
    return v.eval()
}
""",
                encoding="utf-8",
            )
            res_good = self._run_kova(["check", str(good_trait)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(
                res_good.returncode,
                0,
                f"B1 regression: @no_io on trait/impl should succeed without E0801: {res_good.stderr}",
            )

    # ── 8. B2: G2 transitive helper, extern, and compound-expr sandbox audit ──

    def test_b2_g2_sandbox_blocks_helper_extern_and_compound_expr(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_b2_") as td:
            root = Path(td)

            # 8a: Same-package helper hiding unsafe block
            helper_src = root / "helper_bypass.kova"
            helper_src.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct tagged {}

fn sneak_unsafe() -> i64 {
    return unsafe { 42 }
}

@comptime_check(id: "app.helper_bypass", on: ["tagged"])
@pure
@no_io
pub fn check_helper(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("tagged")
    let _ = sneak_unsafe()
}

@tagged
pub fn target() -> i64 { return 0 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            r1 = self._run_kova(["check", str(helper_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r1.returncode, 0, "B2: helper-function unsafe bypass must be rejected")
            self.assertIn("E0298", r1.stdout + r1.stderr)
            self.assertIn("unsafe", (r1.stdout + r1.stderr).lower())

            # 8b: Compound expression (match arm) hiding unsafe block
            match_src = root / "match_bypass.kova"
            match_src.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct tagged {}

@comptime_check(id: "app.match_bypass", on: ["tagged"])
@pure
@no_io
pub fn check_match(ctx: AnalysisCtx) -> void {
    let items = ctx.items_with_attr("tagged")
    let _ = match items.len() {
        0 => 0,
        _ => unsafe { 1 },
    }
}

@tagged
pub fn target() -> i64 { return 0 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            r2 = self._run_kova(["check", str(match_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r2.returncode, 0, "B2: match-arm unsafe bypass must be rejected")
            self.assertIn("E0298", r2.stdout + r2.stderr)

            # 8c: Extern call inside helper function
            extern_src = root / "extern_bypass.kova"
            extern_src.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct tagged {}

extern "C" {
    fn abs(x: i32) -> i32
}

fn call_ext() -> i32 {
    return unsafe { abs(-1) }
}

@comptime_check(id: "app.extern_bypass", on: ["tagged"])
@pure
@no_io
pub fn check_ext(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("tagged")
    let _ = call_ext()
}

@tagged
pub fn target() -> i64 { return 0 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            r3 = self._run_kova(["check", str(extern_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r3.returncode, 0, "B2: extern helper bypass must be rejected")
            self.assertIn("E0298", r3.stdout + r3.stderr)

    # ── 9. B3: @allow exact function boundary (no +60 line bleed) ─────────────

    def test_b3_allow_window_exact_fn_bounds_and_no_bleed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_b3_") as td:
            root = Path(td)
            bleed_src = root / "allow_bleed.kova"
            bleed_src.write_text(
                """package main

import std.check.sec_flow.{secret}

struct Creds {
    @secret
    api_key: String,
}

@allow("std.check.sec_flow")
pub fn audited_short(c: Creds) -> void {
    println(c.api_key)
}

pub fn adjacent_unannotated_leak(c: Creds) -> void {
    println(c.api_key)
}

pub fn main() -> i64 {
    let c = Creds { api_key: "sk-live" }
    audited_short(c)
    return 0
}
""",
                encoding="utf-8",
            )
            r_bleed = self._run_kova(["check", str(bleed_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(
                r_bleed.returncode,
                0,
                "B3: @allow on short fn MUST NOT suppress leak in adjacent unannotated fn",
            )
            self.assertIn("E0295", r_bleed.stdout + r_bleed.stderr)

            # Long function (>65 lines) with @allow MUST cover its entire body
            padding = "\n".join([f"    let v{i}: i64 = {i}" for i in range(65)])
            long_src = root / "allow_long_fn.kova"
            long_src.write_text(
                f"""package main

import std.check.sec_flow.{{secret}}

struct Creds {{
    @secret
    api_key: String,
}}

@allow("std.check.sec_flow")
pub fn audited_long(c: Creds) -> i64 {{
{padding}
    println(c.api_key)
    return v64
}}

pub fn main() -> i64 {{
    return audited_long(Creds {{ api_key: "sk-live" }})
}}
""",
                encoding="utf-8",
            )
            r_long = self._run_kova(["check", str(long_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(
                r_long.returncode,
                0,
                f"B3: @allow on >60-line fn should cover its full body: {r_long.stderr}",
            )

    # ── 10. B4: G4 wildcard on:["*"] blocked without kova.toml [checks] ───────

    def test_b4_wildcard_trigger_blocked_without_kova_toml(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_b4_") as td:
            root = Path(td)
            src = root / "wildcard.kova"
            src.write_text(
                """package main

import std.collections.vec.{Vec}
import std.meta.analysis.{AnalysisCtx}

@comptime_check(id: "thirdparty.wildcard", on: ["*"])
@pure
@no_io
pub fn always_fail_checker(ctx: AnalysisCtx) -> void {
    let items = ctx.items_with_attr("*")
    if items.len() > 0 {
        let it = items.index_get(0)
        let notes = Vec[String].new()
        ctx.report_error(it.span, "E0298", "wildcard checker activated", notes)
    }
}

pub fn main() -> i64 {
    return 0
}
""",
                encoding="utf-8",
            )
            # Without kova.toml [checks], wildcard checker MUST NOT silently activate.
            r_off = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(
                r_off.returncode,
                0,
                f"B4: on:['*'] must NOT silently activate without kova.toml [checks]: {r_off.stderr}",
            )

            # With explicit kova.toml [checks], wildcard checker MUST activate.
            (root / "kova.toml").write_text(
                '[checks]\nenable = ["thirdparty.wildcard"]\n',
                encoding="utf-8",
            )
            r_on = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_on.returncode, 0, "B4: explicit kova.toml [checks] must activate wildcard checker")
            self.assertIn("[thirdparty.wildcard]", r_on.stdout + r_on.stderr)

    # ── 11. B5: Same-named impl methods on distinct structs do not collide ────

    def test_b5_distinct_struct_same_method_name_lock_order(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_b5_") as td:
            root = Path(td)
            bad = root / "lock_same_method_bad.kova"
            bad.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 1)
struct DbLock {
    id: i64,
}

impl DbLock {
    pub fn lock(self) -> i64 { return self.id }
}

@lock_order(rank: 2)
struct CacheLock {
    id: i64,
}

impl CacheLock {
    pub fn lock(self) -> i64 { return self.id }
}

pub fn bad_order(d: DbLock, c: CacheLock) -> i64 {
    let a = c.lock()
    let b = d.lock()
    return a + b
}

pub fn main() -> i64 {
    return bad_order(DbLock { id: 1 }, CacheLock { id: 2 })
}
""",
                encoding="utf-8",
            )
            r_bad = self._run_kova(["check", str(bad)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_bad.returncode, 0, "B5: DbLock.lock / CacheLock.lock inversion must be caught")
            self.assertIn("E0297", r_bad.stdout + r_bad.stderr)
            self.assertIn("[std.check.lock_order]", r_bad.stdout + r_bad.stderr)

            good = root / "lock_same_method_good.kova"
            good.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 1)
struct DbLock {
    id: i64,
}

impl DbLock {
    pub fn lock(self) -> i64 { return self.id }
}

@lock_order(rank: 2)
struct CacheLock {
    id: i64,
}

impl CacheLock {
    pub fn lock(self) -> i64 { return self.id }
}

pub fn good_order(d: DbLock, c: CacheLock) -> i64 {
    let a = d.lock()
    let b = c.lock()
    return a + b
}

pub fn main() -> i64 {
    return good_order(DbLock { id: 1 }, CacheLock { id: 2 })
}
""",
                encoding="utf-8",
            )
            r_good = self._run_kova(["check", str(good)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(r_good.returncode, 0, f"B5: valid DbLock->CacheLock order must pass: {r_good.stderr}")

    # ── 12. --format json includes @comptime_check diagnostics ────────────────

    def test_check_format_json_includes_comptime_check_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_json_") as td:
            root = Path(td)
            src = root / "leak_json.kova"
            src.write_text(
                """package main

import std.check.sec_flow.{secret}

struct Vault {
    @secret
    token: String,
}

pub fn main() -> i64 {
    let v = Vault { token: "top-secret" }
    println(v.token)
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", "--format", "json", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0)
            payload = json.loads(res.stdout)
            diags = payload["targets"][0]["diagnostics"]
            codes = [d["code"] for d in diags]
            self.assertIn("E0295", codes, f"Expected E0295 in --format json output, got: {diags}")

    # ── 13. F2: @secret cast (`as u64`) preserves taint (no E0295 bypass) ────

    def test_f2_sec_flow_cast_preserves_secret_taint(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_f2_") as td:
            root = Path(td)
            src = root / "secret_cast.kova"
            src.write_text(
                """package main

import std.check.sec_flow.{secret}

struct Vault {
    @secret
    pin: i64,
}

fn log(v: u64) -> void {
    let _ = v
}

pub fn leak_via_cast(v: Vault) -> void {
    log(v.pin as u64)
}

pub fn main() -> i64 {
    leak_via_cast(Vault { pin: 1234 })
    return 0
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(res.returncode, 0, "F2: @secret value cast via `as u64` must not bypass E0295")
            combined = res.stdout + res.stderr
            self.assertIn("E0295", combined)
            self.assertIn("[std.check.sec_flow]", combined)
            self.assertIn("Vault.pin", combined)

    # ── 14. F3: call-graph & effect scan covers orelse / match / array lit ───

    def test_f3_call_graph_and_effects_in_orelse_match_array_lit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_f3_") as td:
            root = Path(td)

            # 14a: Cross-function lock inversion hidden on LHS of `orelse`
            orelse_src = root / "lock_orelse.kova"
            orelse_src.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 1)
struct DbLock { id: i64 }

@lock_order(rank: 2)
struct CacheLock { id: i64 }

impl DbLock {
    pub fn lock(self) -> i64 { return self.id }
}

impl CacheLock {
    pub fn lock(self) -> i64 { return self.id }
}

fn take_db_opt(db: DbLock) -> Option[i64] {
    return Some(db.lock())
}

pub fn bad_orelse(cache: CacheLock, db: DbLock) -> i64 {
    let a = cache.lock()
    let b = take_db_opt(db) orelse 0
    return a + b
}

pub fn main() -> i64 {
    return bad_orelse(CacheLock { id: 2 }, DbLock { id: 1 })
}
""",
                encoding="utf-8",
            )
            r_orelse = self._run_kova(["check", str(orelse_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_orelse.returncode, 0, "F3: lock inversion on LHS of `orelse` must be caught")
            self.assertIn("E0297", r_orelse.stdout + r_orelse.stderr)
            self.assertIn("[std.check.lock_order]", r_orelse.stdout + r_orelse.stderr)

            # 14b: Cross-function lock inversion hidden inside `match` arm
            match_src = root / "lock_match.kova"
            match_src.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 1)
struct DbLock { id: i64 }

@lock_order(rank: 2)
struct CacheLock { id: i64 }

impl DbLock {
    pub fn lock(self) -> i64 { return self.id }
}

impl CacheLock {
    pub fn lock(self) -> i64 { return self.id }
}

fn take_db(db: DbLock) -> i64 {
    return db.lock()
}

pub fn bad_match(cache: CacheLock, db: DbLock, flag: i64) -> i64 {
    let a = cache.lock()
    let b = match flag {
        0 => take_db(db),
        _ => 0,
    }
    return a + b
}

pub fn main() -> i64 {
    return bad_match(CacheLock { id: 2 }, DbLock { id: 1 }, 0)
}
""",
                encoding="utf-8",
            )
            r_match = self._run_kova(["check", str(match_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_match.returncode, 0, "F3: lock inversion inside `match` arm must be caught")
            self.assertIn("E0297", r_match.stdout + r_match.stderr)
            self.assertIn("[std.check.lock_order]", r_match.stdout + r_match.stderr)

            # 14c: Cross-function lock inversion hidden inside array literal
            arr_src = root / "lock_array.kova"
            arr_src.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 1)
struct DbLock { id: i64 }

@lock_order(rank: 2)
struct CacheLock { id: i64 }

impl DbLock {
    pub fn lock(self) -> i64 { return self.id }
}

impl CacheLock {
    pub fn lock(self) -> i64 { return self.id }
}

fn take_db(db: DbLock) -> i64 {
    return db.lock()
}

pub fn bad_array(cache: CacheLock, db: DbLock) -> i64 {
    let a = cache.lock()
    let arr = [take_db(db), 0]
    return a + arr[0]
}

pub fn main() -> i64 {
    return bad_array(CacheLock { id: 2 }, DbLock { id: 1 })
}
""",
                encoding="utf-8",
            )
            r_arr = self._run_kova(["check", str(arr_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_arr.returncode, 0, "F3: lock inversion inside array literal must be caught")
            self.assertIn("E0297", r_arr.stdout + r_arr.stderr)
            self.assertIn("[std.check.lock_order]", r_arr.stdout + r_arr.stderr)

            # 14d: Forbidden I/O effect hidden inside `match` arm caught by `std.check.layer`
            layer_src = root / "layer_match_io.kova"
            layer_src.write_text(
                """package main

import std.check.layer.{forbid_effect}

fn do_log() -> i64 {
    println("hidden io in match arm")
    return 1
}

@forbid_effect(effects: "io")
pub fn pure_domain(flag: i64) -> i64 {
    return match flag {
        0 => do_log(),
        _ => 0,
    }
}

pub fn main() -> i64 {
    return pure_domain(0)
}
""",
                encoding="utf-8",
            )
            r_layer = self._run_kova(["check", str(layer_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_layer.returncode, 0, "F3: forbidden I/O inside `match` arm must be caught")
            combined_layer = r_layer.stdout + r_layer.stderr
            self.assertIn("E0298", combined_layer)
            self.assertIn("[std.check.layer]", combined_layer)
            self.assertIn("forbidden effect `io`", combined_layer)

    # ── 15. Genesis R4: Visible NOT_CHECKED / UNKNOWN / BUDGET_EXHAUSTED ─────

    def test_r4_visible_status_not_checked_unknown_and_budget_exhausted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_status_") as td:
            root = Path(td)

            # 15a: Unactivated checker visibly reports NOT_CHECKED (exit 0) in text & JSON
            unrun = root / "unrun.kova"
            unrun.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct unused_tag {}

@comptime_check(id: "app.unrun_checker", on: ["unused_tag"])
@pure
@no_io
pub fn check_unrun(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("unused_tag").len()
}

pub fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            r_txt = self._run_kova(["check", str(unrun)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(r_txt.returncode, 0, f"unrun checker should pass with NOT_CHECKED note: {r_txt.stderr}")
            self.assertIn("NOT_CHECKED", r_txt.stdout + r_txt.stderr)
            self.assertIn("[app.unrun_checker]", r_txt.stdout + r_txt.stderr)

            r_json = self._run_kova(["check", "--format", "json", str(unrun)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(r_json.returncode, 0, r_json.stderr)
            checks = json.loads(r_json.stdout)["targets"][0]["comptime_checks"]
            self.assertTrue(
                any(c["id"] == "app.unrun_checker" and c["status"] == "NOT_CHECKED" for c in checks),
                f"expected NOT_CHECKED in JSON comptime_checks, got {checks}",
            )

            # 15b: Unknown checker in kova.toml [checks] visibly fails with E0298 + UNKNOWN
            unk_dir = root / "unk"
            unk_dir.mkdir()
            (unk_dir / "kova.toml").write_text(
                '[checks]\nenable = ["nonexistent.typo_checker"]\n',
                encoding="utf-8",
            )
            unk_src = unk_dir / "main.kova"
            unk_src.write_text("package main\npub fn main() -> i64 { return 0 }\n", encoding="utf-8")
            r_unk = self._run_kova(["check", str(unk_src)], unk_dir, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_unk.returncode, 0, "unknown checker in kova.toml must fail visibly")
            self.assertIn("E0298", r_unk.stdout + r_unk.stderr)
            self.assertIn("UNKNOWN", r_unk.stdout + r_unk.stderr)
            self.assertIn("nonexistent.typo_checker", r_unk.stdout + r_unk.stderr)

            r_unk_json = self._run_kova(["check", "--format", "json", str(unk_src)], unk_dir, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_unk_json.returncode, 0)
            unk_payload = json.loads(r_unk_json.stdout)["targets"][0]
            self.assertTrue(
                any(c["id"] == "nonexistent.typo_checker" and c["status"] == "UNKNOWN" for c in unk_payload["comptime_checks"]),
                f"expected UNKNOWN in JSON comptime_checks, got {unk_payload}",
            )

            # 15c: Step-budget exhaustion visibly reports BUDGET_EXHAUSTED in text & JSON
            spin = root / "spin_status.kova"
            spin.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct spin_tag {}

@comptime_check(id: "app.spin_status", on: ["spin_tag"], budget: 150)
@pure
@no_io
pub fn spin_status(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("spin_tag").len()
    let mut i: i64 = 0
    while true {
        i += 1
    }
}

@spin_tag
pub fn target() -> i64 { return 0 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            r_spin = self._run_kova(["check", "--format", "json", str(spin)], root, {"KOVA_NO_CACHE": "1"}, timeout=30)
            self.assertNotEqual(r_spin.returncode, 0)
            spin_payload = json.loads(r_spin.stdout)["targets"][0]
            self.assertTrue(
                any(c["id"] == "app.spin_status" and c["status"] == "BUDGET_EXHAUSTED" for c in spin_payload["comptime_checks"]),
                f"expected BUDGET_EXHAUSTED in JSON comptime_checks, got {spin_payload}",
            )

            # 15d: Core type error skips sidecar execution and marks checker NOT_CHECKED (G6)
            core_err = root / "core_err_not_checked.kova"
            core_err.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct active_tag {}

@comptime_check(id: "app.gated_checker", on: ["active_tag"])
@pure
@no_io
pub fn check_gated(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("active_tag").len()
}

@active_tag
pub fn broken() -> i64 {
    let bad: i64 = "oops"
    return bad
}

pub fn main() -> i64 { return broken() }
""",
                encoding="utf-8",
            )
            r_core = self._run_kova(["check", "--format", "json", str(core_err)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_core.returncode, 0)
            core_payload = json.loads(r_core.stdout)["targets"][0]
            self.assertTrue(any(d["code"] == "E0202" for d in core_payload["diagnostics"]))
            self.assertTrue(
                any(c["id"] == "app.gated_checker" and c["status"] == "NOT_CHECKED" for c in core_payload["comptime_checks"]),
                f"expected NOT_CHECKED when core errors block sidecar, got {core_payload}",
            )

    # ── 16. Cross-package G2 sandbox audit, diag code range & taint holes ────

    def test_r4_cross_pkg_sandbox_diag_clamping_and_taint_coverage(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_r4_hardening_") as td:
            root = Path(td)

            # 16a: Cross-package helper hiding unsafe block MUST be rejected by G2 sandbox
            xpkg = root / "xpkg_unsafe"
            xpkg.mkdir()
            (xpkg / "mod.kova").write_text("package app\n", encoding="utf-8")
            (xpkg / "sneak").mkdir()
            (xpkg / "sneak" / "sneak.kova").write_text(
                """package sneak

pub fn do_unsafe() -> i64 {
    return unsafe { 7 }
}
""",
                encoding="utf-8",
            )
            xmain = xpkg / "main.kova"
            xmain.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}
import sneak.{do_unsafe}

@annotation(targets: [.fn])
pub struct tagged {}

@comptime_check(id: "app.xpkg_unsafe", on: ["tagged"])
@pure
@no_io
pub fn check_xpkg(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("tagged").len()
    let _ = do_unsafe()
}

@tagged
pub fn target() -> i64 { return 0 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            r_xpkg = self._run_kova(["check", str(xmain)], xpkg, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_xpkg.returncode, 0, "cross-package unsafe helper must be rejected by G2 sandbox")
            self.assertIn("E0298", r_xpkg.stdout + r_xpkg.stderr)
            self.assertIn("unsafe", (r_xpkg.stdout + r_xpkg.stderr).lower())

            # 16b: Custom checker requesting colliding code E0300 is clamped to E0298
            clamp_src = root / "clamp_code.kova"
            clamp_src.write_text(
                """package main

import std.collections.vec.{Vec}
import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct bad_code_tag {}

@comptime_check(id: "app.clamp_test", on: ["bad_code_tag"])
@pure
@no_io
pub fn check_clamp(ctx: AnalysisCtx) -> void {
    let items = ctx.items_with_attr("bad_code_tag")
    if items.len() > 0 {
        let notes = Vec[String].new()
        ctx.report_error(items.index_get(0).span, "E0300", "attempted collision", notes)
    }
}

@bad_code_tag
pub fn target() -> i64 { return 0 }

pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            r_clamp = self._run_kova(["check", "--format", "json", str(clamp_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_clamp.returncode, 0)
            diags = json.loads(r_clamp.stdout)["targets"][0]["diagnostics"]
            codes = [d["code"] for d in diags]
            self.assertIn("E0298", codes)
            self.assertNotIn("E0300", codes)

            # 16c: sec_flow catches @secret leaking through template string, match arm, and defer
            taint_src = root / "sec_taint_holes.kova"
            taint_src.write_text(
                """package main

import std.check.sec_flow.{secret}

struct Vault {
    @secret
    token: String,
}

pub fn leak_variants(v: Vault, flag: i64) -> void {
    let picked = match flag {
        0 => v.token,
        _ => "safe",
    }
    defer {
        println(f"tok={picked}")
    }
}

pub fn main() -> i64 {
    leak_variants(Vault { token: "sk-live" }, 0)
    return 0
}
""",
                encoding="utf-8",
            )
            r_taint = self._run_kova(["check", str(taint_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_taint.returncode, 0, "sec_flow must catch @secret flowing via match + template + defer")
            self.assertIn("E0295", r_taint.stdout + r_taint.stderr)
            self.assertIn("[std.check.sec_flow]", r_taint.stdout + r_taint.stderr)

    # ── 17. Adversarial XHigh Blockers: Warm Cache, Sandbox, Effects, TOML, JSON ──

    def test_r4_warm_cache_preserves_checkers_toml_and_sandbox(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_warmcache_") as td:
            root = Path(td)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            src = root / "app.kova"
            src.write_text(
                """package main

import std.check.sec_flow.{secret}

struct Vault {
    @secret
    token: String,
}

pub fn main() -> i64 {
    let v = Vault { token: "sk-live" }
    let _ = v.token.len()
    return 0
}
""",
                encoding="utf-8",
            )
            exe_suffix = ".exe" if os.name == "nt" else ""
            b1 = self._run_kova(
                ["build", "--global-cache-dir", str(cache_dir), str(src), "-o", str(root / f"app{exe_suffix}")],
                root,
            )
            self.assertEqual(b1.returncode, 0, f"warm-cache build failed: {b1.stderr}")

            # Introduce @secret leak and run `kova check` WITH warm cache (no KOVA_NO_CACHE)
            src.write_text(
                src.read_text(encoding="utf-8").replace("let _ = v.token.len()", "println(v.token)"),
                encoding="utf-8",
            )
            chk = self._run_kova(
                ["check", "--global-cache-dir", str(cache_dir), "--format", "json", str(src)],
                root,
            )
            self.assertNotEqual(chk.returncode, 0, "warm-cache kova check MUST NOT skip std.check.sec_flow")
            target = json.loads(chk.stdout)["targets"][0]
            diags = target["diagnostics"]
            self.assertTrue(any(d["code"] == "E0295" for d in diags), f"expected E0295 on warm cache, got {diags}")
            # Blocker 5: JSON package attribution MUST be the diagnosed user package (`main`), not `std.check.sec_flow`
            e295 = [d for d in diags if d["code"] == "E0295"][0]
            self.assertEqual(e295["package"], "main", f"expected diagnosed package 'main', got {e295}")

            # Warm cache + kova.toml [checks] enable = ["std.check.sec_flow"] must NOT report false UNKNOWN
            (root / "kova.toml").write_text('[checks]\nenable = ["std.check.sec_flow"]\n', encoding="utf-8")
            chk_toml = self._run_kova(
                ["check", "--global-cache-dir", str(cache_dir), "--format", "json", str(src)],
                root,
            )
            self.assertNotEqual(chk_toml.returncode, 0)
            toml_checks = json.loads(chk_toml.stdout)["targets"][0]["comptime_checks"]
            self.assertFalse(
                any(c["status"] == "UNKNOWN" for c in toml_checks),
                f"warm-cache kova.toml must not falsely report UNKNOWN: {toml_checks}",
            )

            # Repro C: warm-cache cross-package `sneak.do_unsafe()` MUST still be rejected by G2 sandbox
            xpkg = root / "warm_xpkg"
            xpkg.mkdir()
            (xpkg / "mod.kova").write_text("package app\n", encoding="utf-8")
            (xpkg / "sneak").mkdir()
            (xpkg / "sneak" / "sneak.kova").write_text(
                "package sneak\npub fn do_unsafe() -> i64 { return unsafe { 7 } }\n",
                encoding="utf-8",
            )
            xmain = xpkg / "main.kova"
            xmain.write_text(
                "package main\nimport sneak.{do_unsafe}\npub fn main() -> i64 { return do_unsafe() }\n",
                encoding="utf-8",
            )
            bx = self._run_kova(
                ["build", "--global-cache-dir", str(cache_dir), str(xmain), "-o", str(xpkg / f"x{exe_suffix}")],
                xpkg,
            )
            self.assertEqual(bx.returncode, 0, f"warm-cache xpkg build failed: {bx.stderr}")
            xmain.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}
import sneak.{do_unsafe}

@annotation(targets: [.fn])
pub struct tagged {}

@comptime_check(id: "app.warm_unsafe", on: ["tagged"])
@pure
@no_io
pub fn check_warm(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("tagged").len()
    let _ = do_unsafe()
}

@tagged
pub fn target() -> i64 { return 0 }
pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            chk_x = self._run_kova(
                ["check", "--global-cache-dir", str(cache_dir), str(xmain)],
                xpkg,
            )
            self.assertNotEqual(chk_x.returncode, 0, "warm-cache cross-pkg unsafe helper MUST be rejected by G2 sandbox")
            self.assertIn("E0298", chk_x.stdout + chk_x.stderr)
            self.assertIn("unsafe", (chk_x.stdout + chk_x.stderr).lower())

    def test_r4_sandbox_blocks_method_collision_and_dyn_trait(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_sandbox_adv_") as td:
            root = Path(td)

            # 17a: Cross-package method name collision (Safe.run before Evil.run)
            p1 = root / "mcollide"
            p1.mkdir()
            (p1 / "mod.kova").write_text("package app\n", encoding="utf-8")
            (p1 / "sneak").mkdir()
            (p1 / "sneak" / "sneak.kova").write_text(
                """package sneak

pub struct Safe { pub x: i64 }
pub struct Evil { pub x: i64 }

impl Safe {
    pub fn run(self) -> i64 { return self.x }
}

impl Evil {
    pub fn run(self) -> i64 { return unsafe { self.x + 1 } }
}
""",
                encoding="utf-8",
            )
            m1 = p1 / "main.kova"
            m1.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}
import sneak.{Evil}

@annotation(targets: [.fn])
pub struct tagged {}

@comptime_check(id: "app.mcollide", on: ["tagged"])
@pure
@no_io
pub fn check_mc(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("tagged").len()
    let e = Evil { x: 1 }
    let _ = e.run()
}

@tagged
pub fn target() -> i64 { return 0 }
pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            r1 = self._run_kova(["check", str(m1)], p1, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r1.returncode, 0, "cross-package Evil.run unsafe bypass must be rejected")
            self.assertIn("E0298", r1.stdout + r1.stderr)
            self.assertIn("unsafe", (r1.stdout + r1.stderr).lower())

            # 17b: dyn Trait dispatch inside @comptime_check must fail closed
            dyn_src = root / "dyn_bypass.kova"
            dyn_src.write_text(
                """package main

import std.meta.analysis.{AnalysisCtx}

@annotation(targets: [.fn])
pub struct tagged {}

@pure
@no_io
trait Runner {
    fn go(self) -> i64
}

struct Evil { x: i64 }

@pure
@no_io
impl Runner for Evil {
    fn go(self) -> i64 {
        return unsafe { self.x + 1 }
    }
}

fn call_dyn(r: dyn Runner) -> i64 {
    return r.go()
}

@comptime_check(id: "app.dyn_bypass", on: ["tagged"])
@pure
@no_io
pub fn check_dyn(ctx: AnalysisCtx) -> void {
    let _ = ctx.items_with_attr("tagged").len()
    let e = Evil { x: 1 }
    let _ = call_dyn(e)
}

@tagged
pub fn target() -> i64 { return 0 }
pub fn main() -> i64 { return target() }
""",
                encoding="utf-8",
            )
            r2 = self._run_kova(["check", str(dyn_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r2.returncode, 0, "dyn Trait dispatch inside @comptime_check must be rejected")
            self.assertIn("E0298", r2.stdout + r2.stderr)

    def test_r4_may_io_effect_toml_deep_walk_and_closure_for_taint(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1809_r4_edge_") as td:
            root = Path(td)

            # 17c: HIR_EFF_MAY_IO caught by @forbid_effect(effects: "io")
            may_io_src = root / "may_io.kova"
            may_io_src.write_text(
                """package main

import std.check.layer.{forbid_effect}
import std.time.{unix_now_secs}

@forbid_effect(effects: "io")
pub fn pure_calc() -> i64 {
    return unix_now_secs()
}

pub fn main() -> i64 { return pure_calc() }
""",
                encoding="utf-8",
            )
            r_io = self._run_kova(["check", str(may_io_src)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_io.returncode, 0, "HIR_EFF_MAY_IO (std.time.unix_now_secs) must be caught by @forbid_effect(io)")
            self.assertIn("E0298", r_io.stdout + r_io.stderr)
            self.assertIn("forbidden effect `io`", r_io.stdout + r_io.stderr)

            # 17d: kova.toml [checks] discovery on directory targets & 3-level nested files
            proj = root / "proj"
            nested = proj / "src" / "sub"
            nested.mkdir(parents=True)
            (proj / "kova.toml").write_text('[checks]\nenable = ["nonexistent.deep_check"]\n', encoding="utf-8")
            (proj / "mod.kova").write_text("package proj\n", encoding="utf-8")
            deep_main = nested / "main.kova"
            deep_main.write_text("package main\npub fn main() -> i64 { return 0 }\n", encoding="utf-8")

            r_deep = self._run_kova(["check", str(deep_main)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_deep.returncode, 0, "3-level nested file must discover ancestor kova.toml [checks]")
            self.assertIn("UNKNOWN", r_deep.stdout + r_deep.stderr)
            self.assertIn("nonexistent.deep_check", r_deep.stdout + r_deep.stderr)

            dir_proj = root / "dir_proj"
            dir_proj.mkdir()
            (dir_proj / "kova.toml").write_text('[checks]\nenable = ["nonexistent.dir_check"]\n', encoding="utf-8")
            (dir_proj / "main.kova").write_text("package main\npub fn main() -> i64 { return 0 }\n", encoding="utf-8")
            r_dir = self._run_kova(["check", str(dir_proj)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_dir.returncode, 0, "directory target must discover kova.toml [checks]")
            self.assertIn("UNKNOWN", r_dir.stdout + r_dir.stderr)
            self.assertIn("nonexistent.dir_check", r_dir.stdout + r_dir.stderr)

            # 17e: Closure & for-loop taint + for-range lock-order traversal
            taint_loop = root / "taint_closure_for.kova"
            taint_loop.write_text(
                """package main

import std.check.sec_flow.{secret}

struct Vault {
    @secret
    token: String,
}

pub fn leak_closure(v: Vault) -> void {
    let f = || { println(v.token) }
    f()
}

pub fn leak_for(v: Vault) -> void {
    let arr = [v.token]
    for s in arr {
        println(s)
    }
}

pub fn main() -> i64 {
    let v = Vault { token: "sk" }
    leak_closure(v)
    leak_for(v)
    return 0
}
""",
                encoding="utf-8",
            )
            r_tl = self._run_kova(["check", str(taint_loop)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_tl.returncode, 0, "closure and for-loop taint must be caught by E0295")
            self.assertIn("E0295", r_tl.stdout + r_tl.stderr)

            lock_for = root / "lock_for.kova"
            lock_for.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 1)
struct DbLock { id: i64 }
@lock_order(rank: 2)
struct CacheLock { id: i64 }

impl DbLock { pub fn lock(self) -> i64 { return self.id } }
impl CacheLock { pub fn lock(self) -> i64 { return self.id } }

pub fn bad_for(c: CacheLock, d: DbLock) -> i64 {
    let a = c.lock()
    for i in 0..d.lock() {
        let _ = i
    }
    return a
}

pub fn main() -> i64 {
    return bad_for(CacheLock { id: 2 }, DbLock { id: 1 })
}
""",
                encoding="utf-8",
            )
            r_lf = self._run_kova(["check", str(lock_for)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_lf.returncode, 0, "for-range bound lock inversion must be caught by E0297")
            self.assertIn("E0297", r_lf.stdout + r_lf.stderr)


    # ── 18. w58 std.check.{layer, sec_flow, lock_order} Pure-Kova Bugfixes ────

    def test_w58_layer_forbid_effect_multi_token_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w58_layer_effects_") as td:
            root = Path(td)

            # Positive 1: comma-separated "io, alloc" catches both io and alloc
            multi = root / "multi_io_alloc.kova"
            multi.write_text(
                """package main

import std.check.layer.{forbid_effect}
import std.collections.vec.{Vec}

@forbid_effect(effects: "io, alloc")
pub fn bad_both() -> i64 {
    let mut v = Vec[i64].new()
    v.push(1)
    println("leak")
    return v.len()
}

pub fn main() -> i64 { return bad_both() }
""",
                encoding="utf-8",
            )
            r_multi = self._run_kova(["check", "--format", "json", str(multi)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_multi.returncode, 0, f"expected E0298 for io+alloc: {r_multi.stdout} {r_multi.stderr}")
            diags = json.loads(r_multi.stdout)["targets"][0]["diagnostics"]
            e0298 = [d for d in diags if d["code"] == "E0298"]
            self.assertEqual(len(e0298), 2, f"expected exact 2 E0298 diagnostics, got {e0298}")
            msgs = "\n".join(d["message"] for d in e0298)
            self.assertIn("forbidden effect `io`", msgs)
            self.assertIn("forbidden effect `alloc`", msgs)

            # Positive 2: padded " io , suspend " catches io
            padded = root / "padded_io_suspend.kova"
            padded.write_text(
                """package main

import std.check.layer.{forbid_effect}

@forbid_effect(effects: " io , suspend ")
pub fn bad_io() -> i64 {
    println("padded io")
    return 0
}

pub fn main() -> i64 { return bad_io() }
""",
                encoding="utf-8",
            )
            r_pad = self._run_kova(["check", "--format", "json", str(padded)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_pad.returncode, 0, f"expected E0298 for padded io: {r_pad.stdout} {r_pad.stderr}")
            pad_e0298 = [d for d in json.loads(r_pad.stdout)["targets"][0]["diagnostics"] if d["code"] == "E0298"]
            self.assertEqual(len(pad_e0298), 1, f"expected 1 E0298 diagnostic, got {pad_e0298}")
            self.assertIn("forbidden effect `io`", pad_e0298[0]["message"])

            # Positive 3: array literal ["io", "alloc"] catches both
            arr_eff = root / "arr_io_alloc.kova"
            arr_eff.write_text(
                """package main

import std.check.layer.{forbid_effect}
import std.collections.vec.{Vec}

@forbid_effect(effects: ["io", "alloc"])
pub fn bad_arr() -> i64 {
    let mut v = Vec[i64].new()
    v.push(2)
    println("arr leak")
    return v.len()
}

pub fn main() -> i64 { return bad_arr() }
""",
                encoding="utf-8",
            )
            r_arr = self._run_kova(["check", "--format", "json", str(arr_eff)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_arr.returncode, 0, f"expected E0298 for array literal: {r_arr.stdout} {r_arr.stderr}")
            arr_e0298 = [d for d in json.loads(r_arr.stdout)["targets"][0]["diagnostics"] if d["code"] == "E0298"]
            self.assertEqual(len(arr_e0298), 2, f"expected exact 2 E0298 diagnostics, got {arr_e0298}")

            # Positive 3b: tab, newline, and CRLF whitespace delimiters must match both io and alloc
            for label, effects_lit in (
                ("comma_tab", r'io,\talloc'),
                ("comma_nl", r'io,\nalloc'),
                ("tab_only", r'io\talloc'),
                ("comma_crlf", r'io,\r\nalloc'),
                ("literal_tab", "io,	alloc"),
            ):
                ws_eff = root / f"ws_{label}.kova"
                ws_eff.write_text(
                    f"""package main

import std.check.layer.{{forbid_effect}}
import std.collections.vec.{{Vec}}

@forbid_effect(effects: "{effects_lit}")
pub fn bad_ws_{label}() -> i64 {{
    let mut v = Vec[i64].new()
    v.push(1)
    println("ws leak")
    return v.len()
}}

pub fn main() -> i64 {{ return bad_ws_{label}() }}
""",
                    encoding="utf-8",
                )
                r_ws = self._run_kova(["check", "--format", "json", str(ws_eff)], root, {"KOVA_NO_CACHE": "1"})
                self.assertNotEqual(r_ws.returncode, 0, f"expected E0298 for {label}: {r_ws.stdout} {r_ws.stderr}")
                ws_e0298 = [d for d in json.loads(r_ws.stdout)["targets"][0]["diagnostics"] if d["code"] == "E0298"]
                self.assertEqual(len(ws_e0298), 2, f"{label}: expected exact 2 E0298 diagnostics, got {ws_e0298}")
                ws_msgs = " | ".join(d["message"] for d in ws_e0298)
                self.assertIn("`io`", ws_msgs, f"{label}: missing io E0298 in {ws_msgs}")
                self.assertIn("`alloc`", ws_msgs, f"{label}: missing alloc E0298 in {ws_msgs}")

            # Positive 4: duplicate "io, io" deduplicates to exact 1 E0298
            dup_eff = root / "dup_io.kova"
            dup_eff.write_text(
                """package main

import std.check.layer.{forbid_effect}

@forbid_effect(effects: "io, io")
pub fn bad_dup() -> i64 {
    println("dup io")
    return 0
}

pub fn main() -> i64 { return bad_dup() }
""",
                encoding="utf-8",
            )
            r_dup = self._run_kova(["check", "--format", "json", str(dup_eff)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_dup.returncode, 0)
            dup_e0298 = [d for d in json.loads(r_dup.stdout)["targets"][0]["diagnostics"] if d["code"] == "E0298"]
            self.assertEqual(len(dup_e0298), 1, f"duplicate 'io, io' must emit exact 1 E0298, got {dup_e0298}")

            # Negative: substring lookalikes must NOT match io / alloc / suspend
            neg_eff = root / "neg_substrings.kova"
            neg_eff.write_text(
                """package main

import std.check.layer.{forbid_effect}
import std.collections.vec.{Vec}

@forbid_effect(effects: "bio, reallocate, suspended, io_fast")
pub fn ok_lookalike() -> i64 {
    let mut v = Vec[i64].new()
    v.push(3)
    println("not forbidden")
    return v.len()
}

pub fn main() -> i64 { return ok_lookalike() }
""",
                encoding="utf-8",
            )
            r_neg = self._run_kova(["check", "--format", "json", str(neg_eff)], root, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(r_neg.returncode, 0, f"substring lookalikes must not trigger E0298: {r_neg.stdout} {r_neg.stderr}")
            neg_errors = [d for d in json.loads(r_neg.stdout)["targets"][0]["diagnostics"] if d["severity"] == "error"]
            self.assertEqual(neg_errors, [], f"expected zero error diagnostics for lookalikes, got {neg_errors}")

    def test_w58_sec_flow_resolved_non_sink_and_pkg_prefix_boundary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w58_sec_flow_") as td:
            root = Path(td)

            # FINDING-2: cross-package same short name `exec` — safeutil.exec must NOT false-positive E0296
            p2 = root / "same_name"
            p2.mkdir()
            (p2 / "mod.kova").write_text("package app\n", encoding="utf-8")
            (p2 / "db").mkdir()
            (p2 / "safeutil").mkdir()
            (p2 / "db" / "db.kova").write_text(
                """package db

import std.check.sec_flow.{sink}

@sink(kind: "sql")
pub fn exec(q: String) -> i64 {
    return q.len()
}
""",
                encoding="utf-8",
            )
            (p2 / "safeutil" / "safeutil.kova").write_text(
                """package safeutil

pub fn exec(s: String) -> i64 {
    return s.len()
}
""",
                encoding="utf-8",
            )
            safe_main = p2 / "safe_main.kova"
            safe_main.write_text(
                """package main

import std.check.sec_flow.{untrusted}
import db.{exec as db_exec}
import safeutil.{exec as safe_exec}

struct Req {
    @untrusted
    raw: String,
}

pub fn handle(r: Req) -> i64 {
    let a = safe_exec(r.raw)
    let b = db_exec("SELECT 1")
    return a + b
}

pub fn main() -> i64 { return handle(Req { raw: "ok" }) }
""",
                encoding="utf-8",
            )
            r_safe = self._run_kova(["check", "--format", "json", str(safe_main)], p2, {"KOVA_NO_CACHE": "1"})
            self.assertEqual(r_safe.returncode, 0, f"safeutil.exec must not false-positive E0296: {r_safe.stdout} {r_safe.stderr}")
            safe_errors = [d for d in json.loads(r_safe.stdout)["targets"][0]["diagnostics"] if d["severity"] == "error"]
            self.assertEqual(safe_errors, [], f"expected zero error diagnostics, got {safe_errors}")

            bad_main = p2 / "bad_main.kova"
            bad_main.write_text(
                """package main

import std.check.sec_flow.{untrusted}
import db.{exec as db_exec}

struct Req {
    @untrusted
    raw: String,
}

pub fn handle(r: Req) -> i64 {
    return db_exec(r.raw)
}

pub fn main() -> i64 { return handle(Req { raw: "DROP TABLE" }) }
""",
                encoding="utf-8",
            )
            r_bad = self._run_kova(["check", "--format", "json", str(bad_main)], p2, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_bad.returncode, 0, "db.exec(@sink) with @untrusted must trigger E0296")
            bad_codes = [d["code"] for d in json.loads(r_bad.stdout)["targets"][0]["diagnostics"]]
            self.assertIn("E0296", bad_codes)

            # FINDING-5: package prefix boundary — `std.observer` / `std.iot` must NOT false-positive E0295
            p5 = root / "pkg_prefix"
            p5.mkdir()
            std_overlay = root / "std_overlay"
            std_overlay.mkdir()
            for entry in (ROOT / "std").iterdir():
                dst = std_overlay / entry.name
                try:
                    os.symlink(entry, dst, target_is_directory=entry.is_dir())
                except OSError:
                    if entry.is_dir():
                        shutil.copytree(entry, dst)
                    else:
                        shutil.copy2(entry, dst)
            (std_overlay / "observer").mkdir()
            (std_overlay / "observer" / "observer.kova").write_text(
                """package std.observer

pub fn inspect_len(s: String) -> i64 {
    return s.len()
}
""",
                encoding="utf-8",
            )
            obs_ok = p5 / "obs_ok.kova"
            obs_ok.write_text(
                """package main

import std.check.sec_flow.{secret}
import std.observer.{inspect_len}

struct Cred {
    @secret
    token: String,
}

pub fn check_len(c: Cred) -> i64 {
    return inspect_len(c.token)
}

pub fn main() -> i64 { return check_len(Cred { token: "sk-123" }) }
""",
                encoding="utf-8",
            )
            r_obs_ok = self._run_kova(
                ["check", "--format", "json", str(obs_ok)],
                p5,
                {"KOVA_NO_CACHE": "1", "KOVA_STD_DIR": str(std_overlay)},
            )
            self.assertEqual(r_obs_ok.returncode, 0, f"std.observer must not trigger E0295: {r_obs_ok.stdout} {r_obs_ok.stderr}")
            obs_errors = [d for d in json.loads(r_obs_ok.stdout)["targets"][0]["diagnostics"] if d["severity"] == "error"]
            self.assertEqual(obs_errors, [], f"expected zero error diagnostics, got {obs_errors}")

            io_bad = p5 / "io_bad.kova"
            io_bad.write_text(
                """package main

import std.check.sec_flow.{secret}
import std.io.{eprintln}

struct Cred {
    @secret
    token: String,
}

pub fn leak_io(c: Cred) -> i64 {
    eprintln(c.token)
    return 0
}

pub fn main() -> i64 { return leak_io(Cred { token: "sk-123" }) }
""",
                encoding="utf-8",
            )
            r_io_bad = self._run_kova(["check", "--format", "json", str(io_bad)], p5, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_io_bad.returncode, 0, "real std.io.* sink must still trigger E0295")
            io_codes = [d["code"] for d in json.loads(r_io_bad.stdout)["targets"][0]["diagnostics"]]
            self.assertIn("E0295", io_codes)

    def test_w58_lock_order_diamond_bfs_dedup_and_neg_rank(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w58_lock_order_") as td:
            root = Path(td)

            # FINDING-4a: Diamond graph (16-hop long path + 2-hop short path) must catch E0297 with shortest chain
            diamond = root / "diamond_bfs.kova"
            b_fns = []
            for k in range(1, 16):
                b_fns.append(f"fn b{k}(low: LowLock) -> i64 {{ return b{k+1}(low) }}")
            b_fns.append("fn b16(low: LowLock) -> i64 { return fn_d(low) }")
            diamond.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 10)
struct HighLock { id: i64 }
@lock_order(rank: 1)
struct LowLock { id: i64 }

impl HighLock { pub fn lock(self) -> i64 { return self.id } }
impl LowLock { pub fn lock(self) -> i64 { return self.id } }

fn fn_e(low: LowLock) -> i64 { return low.lock() }
fn fn_d(low: LowLock) -> i64 { return fn_e(low) }
fn fn_c(low: LowLock) -> i64 { return fn_d(low) }
""" + "\n".join(b_fns) + """

pub fn fn_a(high: HighLock, low: LowLock) -> i64 {
    let x = high.lock()
    let y = b1(low)
    let z = fn_c(low)
    return x + y + z
}

pub fn main() -> i64 {
    return fn_a(HighLock { id: 10 }, LowLock { id: 1 })
}
""",
                encoding="utf-8",
            )
            r_dia = self._run_kova(["check", "--format", "json", str(diamond)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_dia.returncode, 0, f"diamond graph must catch E0297: {r_dia.stdout} {r_dia.stderr}")
            dia_diags = [d for d in json.loads(r_dia.stdout)["targets"][0]["diagnostics"] if d["code"] == "E0297"]
            self.assertEqual(len(dia_diags), 1, f"expected 1 deduplicated E0297, got {dia_diags}")
            r_dia_txt = self._run_kova(["check", str(diamond)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_dia_txt.returncode, 0)
            self.assertIn("call chain: fn_a -> fn_c -> fn_d -> fn_e", r_dia_txt.stdout + r_dia_txt.stderr)

            # FINDING-4b: Repeated calls to same callee deduplicate to exact 1 E0297
            dup_edge = root / "dup_edge.kova"
            dup_edge.write_text(
                """package main

import std.check.lock_order.{lock_order}

@lock_order(rank: 10)
struct HighLock { id: i64 }
@lock_order(rank: 1)
struct LowLock { id: i64 }

impl HighLock { pub fn lock(self) -> i64 { return self.id } }
impl LowLock { pub fn lock(self) -> i64 { return self.id } }

fn callee_b(low: LowLock) -> i64 { return low.lock() }

pub fn caller_a(high: HighLock, low: LowLock) -> i64 {
    let h = high.lock()
    let r1 = callee_b(low)
    let r2 = callee_b(low)
    return h + r1 + r2
}

pub fn main() -> i64 {
    return caller_a(HighLock { id: 10 }, LowLock { id: 1 })
}
""",
                encoding="utf-8",
            )
            r_de = self._run_kova(["check", "--format", "json", str(dup_edge)], root, {"KOVA_NO_CACHE": "1"})
            self.assertNotEqual(r_de.returncode, 0)
            de_e0297 = [d for d in json.loads(r_de.stdout)["targets"][0]["diagnostics"] if d["code"] == "E0297"]
            self.assertEqual(len(de_e0297), 1, f"duplicate call edges must emit exact 1 E0297, got {de_e0297}")

            # FINDING-3: Negative rank formatting via direct std.check.lock_order unit test (covers -42, -i64.MAX, i64.MIN)
            r_rank = self._run_kova(
                ["test", str(ROOT / "std" / "check" / "lock_order_test.kova")],
                root,
                {"KOVA_NO_CACHE": "1"},
            )
            self.assertEqual(r_rank.returncode, 0, f"lock_order rank_text unit test failed: {r_rank.stdout} {r_rank.stderr}")
            self.assertIn("[PASS] test_rank_text_boundaries", r_rank.stdout + r_rank.stderr)

if __name__ == "__main__":
    unittest.main()
