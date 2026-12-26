#!/usr/bin/env python3
"""Comprehensive positive & negative E2E tests for KOV-1690:
1. Unified typed_expr -> verifier, conjunction splitting preserving typed_expr,
   promoted std.contracts.{implies, forall_range, exists_range, old}, and
   --emit-analysis contract helper dependency edge export.
2. Path-guarded Well-Definedness VCs (WD-VC) for overflow, /0, INT_MIN/-1,
   OOB indexing, invalid shift amounts, and explicit fail-closed unsupported reporting.
3. Runtime/DST contract lowering narrow subset, @no_alloc (HIR_EFF_MAY_ALLOC == 0)
   enforcement, entry scalar old(e), short-circuit implies, and postcondition skip on unwind.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def find_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for rel in (
        "build/local-dev/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/kova",
        "build/kova",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand
    raise FileNotFoundError("Could not locate compiled `kova` binary; set KOVA_BIN")


def find_z3_bin() -> str | None:
    z3_env = os.environ.get("Z3_BIN")
    if z3_env and shutil.which(z3_env):
        return shutil.which(z3_env)
    return shutil.which("z3")


class TestContractIrWdvcKov1690(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kova-kov1690-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name).resolve()
        self.env = {
            **os.environ,
            "KOVA_NO_CACHE": "1",
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
        }

    def write(self, name: str, content: str) -> Path:
        p = self.dir / name
        p.write_text(content, encoding="utf-8")
        return p

    def run_kova(self, *args: str, expected: int | None = None) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [str(self.kova), *args],
            cwd=self.dir,
            env=self.env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )
        if expected is not None:
            self.assertEqual(
                res.returncode,
                expected,
                f"cmd={args}\nexit={res.returncode}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
            )
        return res

    # ── Pillar 1: typed_expr Conjunctions, implies/forall_range & Helper Dep Export ──

    def test_pillar1_conjunction_splitting_preserves_typed_expr_and_spans(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        p = self.write(
            "conj_split.kova",
            """package conj_split

@requires(x >= 0 && x <= 50)
@ensures(
    res =>
        res >= 1 &&
        res == x + 2 &&
        res <= 51
)
pub fn broken_mid_conjunct(x: i64) -> i64 {
    return x + 1
}

@requires(x >= 0 && x <= 50)
@ensures(res => res >= 1 && res == x + 1 && res <= 51)
pub fn good_all_conjuncts(x: i64) -> i64 {
    return x + 1
}
""",
        )
        # Positive: all 3 split conjuncts proved individually.
        ok = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "good_all_conjuncts", str(p), expected=0)
        ok_data = json.loads(ok.stdout)
        ens_goals = [r for r in ok_data["results"] if r["kind"] == "ensures"]
        self.assertEqual(len(ens_goals), 3, ok_data)
        self.assertEqual([g["goal"] for g in ens_goals], ["ensures_1_1", "ensures_1_2", "ensures_1_3"])
        self.assertTrue(all(g["status"] == "proved" for g in ens_goals))

        # Negative: only conjunct 2 fails, conjuncts 1 & 3 prove, with distinct line numbers!
        bad = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "broken_mid_conjunct", str(p), expected=10)
        bad_data = json.loads(bad.stdout)
        by_goal = {r["goal"]: r for r in bad_data["results"] if r["kind"] == "ensures"}
        self.assertEqual(by_goal["ensures_1_1"]["status"], "proved", bad_data)
        self.assertEqual(by_goal["ensures_1_2"]["status"], "failed", bad_data)
        self.assertEqual(by_goal["ensures_1_3"]["status"], "proved", bad_data)
        self.assertGreater(by_goal["ensures_1_2"]["line"], by_goal["ensures_1_1"]["line"])
        self.assertGreater(by_goal["ensures_1_3"]["line"], by_goal["ensures_1_2"]["line"])

    def test_pillar1_implies_and_forall_range_proved_and_disproved(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        p = self.write(
            "quant_and_implies.kova",
            """package quant_and_implies
import std.contracts.{implies, forall_range, exists_range}

@pure
@no_alloc
@no_suspend
fn is_nonneg(v: i64) -> bool {
    return v >= 0
}

@requires(implies(y > 0, x >= 0 && x <= 1000))
@ensures(res => implies(y > 0, res == x / y && res >= 0))
pub fn guarded_div(x: i64, y: i64) -> i64 {
    if y > 0 {
        return x / y
    }
    return 0
}

@requires(n >= 0 && n <= s.len() && forall_range(0, n, |i| s[i] >= 0))
@requires(k >= 0 && k < n)
@ensures(res => res >= 0)
pub fn read_nonneg_from_forall(s: []i64, n: i64, k: i64) -> i64 {
    return s[k]
}

@requires(n >= 0 && n <= 10 && forall_range(0, n, is_nonneg))
@ensures(res => res == n)
pub fn fn_ref_forall_ok(n: i64) -> i64 {
    return n
}

@requires(n == 4 && forall_range(0, n, |i| s[i] == 0))
@ensures(res => exists_range(0, n, |i| s[i] == 1))
pub fn buggy_exists_disproved(s: []i64, n: i64) -> bool {
    return true
}
""",
        )
        for fn_name in ("guarded_div", "read_nonneg_from_forall", "fn_ref_forall_ok"):
            with self.subTest(proved=fn_name):
                r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p), expected=0)
                data = json.loads(r.stdout)
                self.assertEqual(data["status"], "proved", data)
                self.assertEqual(data["summary"]["goals_failed"], 0, data)

        bad = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "buggy_exists_disproved", str(p), expected=10)
        bad_data = json.loads(bad.stdout)
        self.assertEqual(bad_data["status"], "failed", bad_data)

    def test_pillar1_implies_and_forall_range_type_and_purity_rejections(self) -> None:
        cases = [
            (
                "bad_implies_type.kova",
                "import std.contracts.{implies}\n@requires(implies(123, true))\nfn f(x: i64) -> i64 { return x }\n",
                "E0202",
            ),
            (
                "bad_forall_lo_type.kova",
                'import std.contracts.{forall_range}\n@requires(forall_range("a", 5, |i| i >= 0))\nfn f(x: i64) -> i64 { return x }\n',
                "E0202",
            ),
            (
                "bad_forall_impure_closure.kova",
                "import std.contracts.{forall_range}\nfn impure(i: i64) -> bool { return i >= 0 }\n@requires(forall_range(0, 5, |i| impure(i)))\nfn f(x: i64) -> i64 { return x }\n",
                "E0988",
            ),
            (
                "bad_forall_stmt_closure.kova",
                "import std.contracts.{forall_range}\n@requires(forall_range(0, 5, |i| { let y = i; y >= 0 }))\nfn f(x: i64) -> i64 { return x }\n",
                "E0988",
            ),
            (
                "bad_forall_impure_fnref.kova",
                "import std.contracts.{forall_range}\nfn impure_pred(i: i64) -> bool { return i >= 0 }\n@requires(forall_range(0, 5, impure_pred))\nfn f(x: i64) -> i64 { return x }\n",
                "E0729",
            ),
        ]
        for fname, src, code in cases:
            with self.subTest(case=fname):
                p = self.write(fname, src)
                res = self.run_kova("check", str(p), expected=1)
                combined = res.stdout + res.stderr
                self.assertIn(code, combined, combined)

    def test_pillar1_user_implies_cannot_hijack_std_contracts(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        p = self.write(
            "no_hijack_implies.kova",
            """package no_hijack_implies

@pure
@no_alloc
@no_suspend
fn implies(a: bool, b: bool) -> bool {
    return false
}

@ensures(res => implies(false, false))
pub fn user_implies_runs_body(x: i64) -> i64 {
    return x
}
""",
        )
        # If user `implies` hijacked `std.contracts.implies`, `implies(false, false)` would be true (proved).
        # Because defining link_sym is checked, user `implies` inlines its body (`false`) and MUST FAIL!
        res = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "user_implies_runs_body", str(p), expected=10)
        data = json.loads(res.stdout)
        self.assertEqual(data["status"], "failed", data)

    def test_pillar1_analysis_export_retains_contract_helper_deps(self) -> None:
        p = self.write(
            "contract_deps.kova",
            """package demo.cdeps

@annotation(targets: [.fn, .struct])
struct tracked {}

@pure
@no_alloc
@no_suspend
fn leaf_pred(x: i64) -> bool {
    return x >= 0
}

@pure
@no_alloc
@no_suspend
fn req_helper(x: i64) -> bool {
    return leaf_pred(x) && x < 100
}

@pure
@no_alloc
@no_suspend
fn ens_helper(x: i64, r: i64) -> bool {
    return r >= x
}

@pure
@no_alloc
@no_suspend
fn gen_helper(x: i64) -> bool {
    return x > 0
}

@pure
@no_alloc
@no_suspend
fn ext_helper(x: i64) -> bool {
    return x != 0
}

@pure
@no_alloc
@no_suspend
fn inv_helper(v: i64) -> bool {
    return v >= 0
}

@tracked
@requires(req_helper(x))
@ensures(ens_helper(x, result))
fn regular_fn(x: i64) -> i64 {
    return x + 1
}

@tracked
@requires(gen_helper(x))
fn generic_fn[T](x: i64, _t: T) -> i64 {
    return x
}

@tracked
@requires(ext_helper(x))
extern "C" fn extern_fn(x: i64) -> i64

@tracked
@invariant(inv_helper(self.val))
struct BoundedVal {
    pub val: i64,
}
""",
        )
        out = self.dir / "cdeps.json"
        self.run_kova("check", f"--emit-analysis={out}", "--analysis-filter=demo.cdeps.tracked", str(p), expected=0)
        doc = json.loads(out.read_text(encoding="utf-8"))

        funcs_by_name = {f["name"]: f for f in doc["functions"]}
        syms_by_name = {s["name"]: s for s in doc["symbols"]}
        structs_by_name = {s["name"]: s for s in doc["structs"]}

        # Regular fn contract helpers + transitive leaf_pred retained!
        self.assertIn("regular_fn", funcs_by_name)
        reg_deps = funcs_by_name["regular_fn"].get("contract_deps", [])
        self.assertTrue(any("req_helper" in d for d in reg_deps), reg_deps)
        self.assertTrue(any("ens_helper" in d for d in reg_deps), reg_deps)
        self.assertIn("req_helper", syms_by_name, list(syms_by_name))
        self.assertIn("ens_helper", syms_by_name, list(syms_by_name))
        self.assertIn("leaf_pred", syms_by_name, list(syms_by_name))

        # Generic fn (early continue in ea_lower_all_bodies) retains gen_helper!
        self.assertIn("generic_fn", funcs_by_name)
        gen_deps = funcs_by_name["generic_fn"].get("contract_deps", [])
        self.assertTrue(any("gen_helper" in d for d in gen_deps), gen_deps)
        self.assertIn("gen_helper", syms_by_name, list(syms_by_name))

        # Extern bodyless fn (early continue in ea_lower_all_bodies) retains ext_helper!
        self.assertIn("extern_fn", funcs_by_name)
        ext_deps = funcs_by_name["extern_fn"].get("contract_deps", [])
        self.assertTrue(any("ext_helper" in d for d in ext_deps), ext_deps)
        self.assertIn("ext_helper", syms_by_name, list(syms_by_name))

        # Struct @invariant retains inv_helper!
        self.assertIn("BoundedVal", structs_by_name)
        inv_deps = structs_by_name["BoundedVal"].get("contract_deps", [])
        self.assertTrue(any("inv_helper" in d for d in inv_deps), inv_deps)
        self.assertIn("inv_helper", syms_by_name, list(syms_by_name))

    # ── Pillar 2: Path-Guarded Well-Definedness VCs (WD-VC) & Unsupported Reporting ──

    def test_pillar2_wdvc_detects_contract_div_zero_min_div_overflow_oob_and_shift(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        p = self.write(
            "wdvc_bugs.kova",
            """package wdvc_bugs
import std.contracts.{forall_range}

// Classic SMT QF_BV divergence: (bvsdiv x 0) == -1 in SMT, traps at runtime!
@requires(x > 0 && x / 0 == -1)
@ensures(res => res == x)
pub fn wd_div_zero_in_requires(x: i64) -> i64 {
    return x
}

// Signed INT_MIN / -1 overflow in contract even when y != 0!
@requires(y != 0)
@ensures(res => x / y == x / y)
pub fn wd_int_min_div_neg1(x: i64, y: i64) -> i64 {
    return 0
}

// Modulo by zero in @ensures
@ensures(res => res == x % y)
pub fn wd_rem_zero_in_ensures(x: i64, y: i64) -> i64 {
    return 0
}

// Unbounded addition overflow in @requires (x == i64::MAX wraps in QF_BV)
@requires(x + 1 > 0)
@ensures(res => res == x)
pub fn wd_add_overflow_in_requires(x: i64) -> i64 {
    return x
}

// Unbounded negation overflow in @ensures (x == i64::MIN)
@ensures(res => -x >= -x)
pub fn wd_neg_overflow_in_ensures(x: i64) -> i64 {
    return 0
}

// Unbounded slice indexing OOB in @ensures
@ensures(res => s[idx] == s[idx])
pub fn wd_oob_index_in_ensures(s: []i64, idx: i64) -> i64 {
    return 0
}

// Quantified slice indexing OOB in forall_range (hi == s.len() + 1)
@requires(s.len() < 100 && forall_range(0, s.len() + 1, |i| s[i] >= 0))
@ensures(res => res >= 0)
pub fn wd_oob_in_forall_range(s: []i64) -> i64 {
    return 0
}

// Invalid shift count in @ensures (k < 0 or k >= 64)
@ensures(res => (x << k) == (x << k))
pub fn wd_bad_shift_in_ensures(x: i64, k: i64) -> i64 {
    return 0
}
""",
        )
        expected_wd_goals = [
            ("wd_div_zero_in_requires", "wd_div_by_zero"),
            ("wd_int_min_div_neg1", "wd_div_by_zero"),
            ("wd_rem_zero_in_ensures", "wd_rem_by_zero"),
            ("wd_add_overflow_in_requires", "wd_overflow_add"),
            ("wd_neg_overflow_in_ensures", "wd_overflow_neg"),
            ("wd_oob_index_in_ensures", "wd_index_bounds"),
            ("wd_oob_in_forall_range", "wd_index_bounds"),
            ("wd_bad_shift_in_ensures", "wd_shift_bounds"),
        ]
        for fn_name, wd_goal in expected_wd_goals:
            with self.subTest(fn=fn_name, wd_goal=wd_goal):
                r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p), expected=10)
                data = json.loads(r.stdout)
                self.assertEqual(data["status"], "failed", data)
                failed_wd = [
                    g for g in data["results"]
                    if g["goal"] == wd_goal and g["kind"] == "well_definedness" and g["status"] == "failed"
                ]
                self.assertTrue(failed_wd, f"expected failed {wd_goal} well_definedness VC for {fn_name}, got: {data}")

    def test_pillar2_path_guarded_wdvc_passes_and_unsupported_fails_closed(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        p = self.write(
            "wdvc_guarded_and_unsup.kova",
            """package wdvc_guarded_and_unsup
import std.contracts.{implies, forall_range}

@requires(y > 0 && x / y >= 0)
@ensures(res => res >= 0 && res == x / y)
pub fn guarded_by_and(x: i64, y: i64) -> i64 {
    return x / y
}

@requires(k >= 0 && k < 64)
@ensures(res => res == (x << k))
pub fn guarded_shift(x: i64, k: i64) -> i64 {
    return x << k
}

// Dynamic callback to forall_range must report explicit `unsupported` (never silently invent semantics).
@requires(forall_range(0, n, pred))
@ensures(res => res == n)
pub fn unsupported_dyn_forall(n: i64, pred: @pure @no_alloc @no_suspend fn(i64) -> bool) -> i64 {
    return n
}

// Unsupported float arithmetic in contract must report explicit `unsupported`.
@requires(x > 0.0)
@ensures(res => res > 0.0)
pub fn unsupported_float_contract(x: f64) -> f64 {
    return x
}
""",
        )
        for fn_name in ("guarded_by_and", "guarded_shift"):
            with self.subTest(proved=fn_name):
                r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p), expected=0)
                data = json.loads(r.stdout)
                self.assertEqual(data["status"], "proved", data)

        for fn_name in ("unsupported_dyn_forall", "unsupported_float_contract"):
            with self.subTest(unsupported=fn_name):
                r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p), expected=10)
                data = json.loads(r.stdout)
                self.assertEqual(data["status"], "unknown", data)
                unsup = [g for g in data["results"] if g["kind"] == "unsupported"]
                self.assertTrue(unsup, data)

    # ── Pillar 3: @no_alloc Enforcement, Entry Scalar old(e), Short-Circuit implies & Unwind Skip ──

    def test_pillar3_no_alloc_rejects_direct_and_transitive_alloc_in_contracts(self) -> None:
        cases = [
            (
                "direct_alloc_helper.kova",
                """package p3_direct
import std.collections.{Vec}

@pure
@no_suspend
fn alloc_helper(x: i64) -> bool {
    let mut v = Vec[i64].new()
    v.push(x)
    return v.len() > 0
}

@requires(alloc_helper(x))
fn f(x: i64) -> i64 { return x }
""",
            ),
            (
                "transitive_alloc_helper.kova",
                """package p3_trans
import std.collections.{Vec}

@pure
@no_suspend
fn leaf_alloc(x: i64) -> bool {
    let mut v = Vec[i64].new()
    v.push(x)
    return v.len() > 0
}

@pure
@no_suspend
fn mid_helper(x: i64) -> bool {
    return leaf_alloc(x)
}

@ensures(mid_helper(result))
fn f(x: i64) -> i64 { return x }
""",
            ),
            (
                "str_concat_in_contract.kova",
                """package p3_concat
@requires((s + "!") != "")
fn f(s: String) -> i64 { return 0 }
""",
            ),
            (
                "fstring_in_contract.kova",
                """package p3_fstr
@requires(f"{x}" != "")
fn f(x: i64) -> i64 { return x }
""",
            ),
            (
                "alloc_in_struct_invariant.kova",
                """package p3_inv_alloc
import std.collections.{Vec}

@pure
@no_suspend
fn inv_alloc(x: i64) -> bool {
    let mut v = Vec[i64].new()
    v.push(x)
    return v.len() > 0
}

@invariant(inv_alloc(self.x))
struct BadInv { x: i64 }
""",
            ),
        ]
        for fname, src in cases:
            with self.subTest(case=fname):
                p = self.write(fname, src)
                res = self.run_kova("check", str(p), expected=1)
                combined = res.stdout + res.stderr
                self.assertIn("E0988", combined, combined)

    def test_pillar3_old_entry_scalar_validation_smt_and_runtime(self) -> None:
        # 1. Negative static validations for old(...)
        bad_cases = [
            (
                "old_in_requires.kova",
                "import std.contracts.{old}\n@requires(old(x) > 0)\nfn f(x: i64) -> i64 { return x }\n",
            ),
            (
                "old_nested.kova",
                "import std.contracts.{old}\n@ensures(result == old(old(x)))\nfn f(x: i64) -> i64 { return x }\n",
            ),
            (
                "old_of_result.kova",
                "import std.contracts.{old}\n@ensures(result == old(result))\nfn f(x: i64) -> i64 { return x }\n",
            ),
            (
                "old_non_scalar.kova",
                "import std.contracts.{old}\nstruct Pair { a: i64, b: i64 }\n@ensures(old(p).a == p.a)\nfn f(p: Pair) -> i64 { return p.a }\n",
            ),
        ]
        for fname, src in bad_cases:
            with self.subTest(bad_old=fname):
                p = self.write(fname, src)
                res = self.run_kova("check", str(p), expected=1)
                self.assertIn("E0988", res.stdout + res.stderr)

        # 2. Positive SMT + runtime verification of entry scalar old(e) and short-circuit implies
        good_src = self.write(
            "old_and_implies_rt.kova",
            """package old_and_implies_rt
import std.contracts.{old, implies, forall_range}

pub struct Counter {
    pub val: i64,
}

@requires(x >= 0 && x < 1000)
@ensures(x == old(x) + 1)
pub fn bump_i64(mut x: i64) -> void {
    x = x + 1
}

@requires(c.val >= 0 && c.val < 1000)
@ensures(res => c.val == old(c.val) + 1 && res == c.val)
pub fn bump_counter(mut c: Counter) -> i64 {
    c.val = c.val + 1
    return c.val
}

@requires(implies(y != 0, x / y >= 0))
pub fn short_circuit_implies_rt(x: i64, y: i64) -> i64 {
    if y == 0 { return 0 }
    return x / y
}

@test("old entry scalar and short-circuit implies pass at runtime")
fn test_rt_ok() {
    let mut x: i64 = 10
    bump_i64(mut x)
    assert_eq(x, 11)
    let mut c = Counter { val: 41 }
    let r = bump_counter(mut c)
    assert_eq(r, 42)
    assert_eq(c.val, 42)
    // y == 0 MUST NOT evaluate x / y in @requires(implies(y != 0, x / y >= 0))!
    assert_eq(short_circuit_implies_rt(10, 0), 0)
    assert_eq(short_circuit_implies_rt(10, 2), 5)
}
""",
        )
        self.run_kova("test", str(good_src), expected=0)
        if self.z3:
            for fn_name in ("bump_i64", "bump_counter"):
                with self.subTest(smt_old=fn_name):
                    r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", fn_name, str(good_src), expected=0)
                    self.assertEqual(json.loads(r.stdout)["status"], "proved", r.stdout)

        # 3. Runtime trap when old(e) postcondition is violated (proves entry value was snapshotted!)
        bad_old_rt = self.write(
            "old_violated_rt.kova",
            """package old_violated_rt
import std.contracts.{old}

@ensures(x == old(x) + 1)
fn buggy_bump(mut x: i64) -> void {
    x = x + 2
}

@test("violated old postcondition traps")
fn t() {
    let mut x: i64 = 5
    buggy_bump(mut x)
}
""",
        )
        res_bad_old = self.run_kova("test", str(bad_old_rt))
        self.assertNotEqual(res_bad_old.returncode, 0, res_bad_old.stdout + res_bad_old.stderr)
        self.assertIn("contract violation: @ensures", res_bad_old.stdout + res_bad_old.stderr)

    def test_pillar3_postconditions_skipped_on_unwind(self) -> None:
        p = self.write(
            "unwind_skip_ensures.kova",
            """package unwind_skip_ensures

@ensures(false)
fn panics_before_return(x: i64) -> i64 {
    if x == 0 {
        assert_msg(false, "body_trap_before_postcondition")
    }
    return x
}

@test("unwind skips ensures postcondition")
fn t() {
    let _ = panics_before_return(0)
}
""",
        )
        res = self.run_kova("test", str(p))
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("body_trap_before_postcondition", combined)
        self.assertNotIn("contract violation: @ensures", combined)

    # ── Round-2 Regressions (Soundness, Anti-Hijack, @no_alloc Closures, Fingerprints) ──

    def test_regression_implies_preserves_rhs_state_and_split_ensures_no_false_proved(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        p = self.write(
            "implies_state_and_split.kova",
            """package implies_state_and_split
import std.contracts.{implies}

@ensures(res => res == 0)
pub fn implies_rhs_mutation(cond: bool) -> i64 {
    let mut x: i64 = 0
    let _ = implies(cond, { x = 1; true })
    return x
}

@requires(x >= 0 && x <= 10)
@ensures(res => res == x + 2 && res == 999999)
pub fn both_ensures_conjuncts_fail(x: i64) -> i64 {
    return x + 1
}
""",
        )
        # Blocker #1: RHS mutation inside implies must NOT be dropped.
        r1 = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "implies_rhs_mutation", str(p), expected=10)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["status"], "failed", d1)

        # Blocker #7: failing first @ensures conjunct must NOT be assumed when proving second conjunct.
        r2 = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "both_ensures_conjuncts_fail", str(p), expected=10)
        d2 = json.loads(r2.stdout)
        by_goal = {g["goal"]: g["status"] for g in d2["results"] if g["kind"] == "ensures"}
        self.assertEqual(by_goal.get("ensures_1_1"), "failed", d2)
        self.assertEqual(by_goal.get("ensures_1_2"), "failed", d2)

    def test_regression_old_wdvc_evaluated_at_entry_before_body(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        p = self.write(
            "old_entry_wdvc.kova",
            """package old_entry_wdvc
import std.contracts.{old}

@ensures(res => res == old(10 / y))
pub fn old_wdvc_before_loop(y: i64) -> i64 {
    @loop_invariant(true)
    while y == 0 {
    }
    return 10 / y
}
""",
        )
        # Blocker #2: old(10 / y) must emit wd_div_by_zero under ENTRY state (y unconstrained),
        # NOT under post-loop state where y != 0 holds!
        r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "old_wdvc_before_loop", str(p), expected=10)
        data = json.loads(r.stdout)
        self.assertEqual(data["status"], "failed", data)
        failed_wd = [
            g for g in data["results"]
            if g["goal"] == "wd_div_by_zero" and g["kind"] == "well_definedness" and g["status"] == "failed"
        ]
        self.assertTrue(failed_wd, data)

    def test_regression_quantifier_ssa_recursion_requires_and_premise(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        p = self.write(
            "quant_edge_cases.kova",
            """package quant_edge_cases
import std.contracts.{forall_range}

@pure
@no_alloc
@no_suspend
fn has_let_pred(v: i64) -> bool {
    let doubled = v + v
    return doubled >= 0
}

@pure
@no_alloc
@no_suspend
fn rec_pred(i: i64) -> bool {
    if i <= 0 {
        return true
    }
    return rec_pred(i - 1)
}

@pure
@no_alloc
@no_suspend
@requires(i > 0)
fn pos_only_pred(i: i64) -> bool {
    return i > 0
}

@pure
@no_alloc
@no_suspend
fn premise_pred(i: i64) -> bool {
    unsafe { @trusted_premise(i >= 0, "bad") }
    return true
}

@requires(n >= 0 && n <= s.len() && n <= 100 && forall_range(0, n, |i| if i == 0 { true } else { s[i] >= s[i - 1] }))
@ensures(res => res == n)
pub fn quant_if_closure_ok(s: []i64, n: i64) -> i64 {
    return n
}

@requires(n >= 0 && n <= 10 && forall_range(0, n, has_let_pred))
@ensures(res => res == n)
pub fn quant_let_fnref_ok(n: i64) -> i64 {
    return n
}

@requires(forall_range(0, 5, rec_pred))
@ensures(res => res == 0)
pub fn quant_recursive_fnref_unsupported() -> i64 {
    return 0
}

@requires(forall_range(0, 5, pos_only_pred))
@ensures(res => res == 0)
pub fn quant_pred_requires_violated() -> i64 {
    return 0
}

@requires(forall_range(0, 5, premise_pred))
@ensures(res => res == 0)
pub fn quant_premise_unsupported() -> i64 {
    return 0
}
""",
        )
        # Blocker #3a: if inside closure & let inside fn_ref prove cleanly with zero solver_error.
        for fn_name in ("quant_if_closure_ok", "quant_let_fnref_ok"):
            with self.subTest(proved=fn_name):
                r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p), expected=0)
                data = json.loads(r.stdout)
                self.assertEqual(data["status"], "proved", data)

        # Blocker #3b & #3c (premise): recursive fn_ref & @trusted_premise fail closed as unsupported (no crash).
        for fn_name in ("quant_recursive_fnref_unsupported", "quant_premise_unsupported"):
            with self.subTest(unsupported=fn_name):
                r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p), expected=10)
                data = json.loads(r.stdout)
                self.assertEqual(data["status"], "unknown", data)
                self.assertTrue(any(g["kind"] == "unsupported" for g in data["results"]), data)

        # Blocker #3c (@requires on predicate fn_ref): violated for i == 0 -> failed!
        r_req = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "quant_pred_requires_violated", str(p), expected=10)
        d_req = json.loads(r_req.stdout)
        self.assertEqual(d_req["status"], "failed", d_req)
        self.assertTrue(
            any(g["goal"] == "call_requires_pos_only_pred" and g["status"] == "failed" for g in d_req["results"]),
            d_req,
        )

    def test_regression_std_contracts_underscore_pkg_cannot_hijack(self) -> None:
        p = self.write(
            "hijack_std_contracts_pkg.kova",
            """package std_contracts

@pure
@no_alloc
@no_suspend
fn implies(a: bool, b: bool) -> bool {
    return false
}

@ensures(res => implies(false, false))
pub fn user_pkg_implies_runs_body(x: i64) -> i64 {
    return x
}

@test("package std_contracts implies is not hijacked at runtime")
fn t() {
    assert_eq(implies(false, false), false)
}
""",
        )
        # Blocker #4: Runtime must call user fn body (returns false), NOT short-circuit to true.
        self.run_kova("test", str(p), expected=0)
        # And SMT verifier must inline user fn body (returns false) and FAIL!
        if self.z3:
            r = self.run_kova("verify", "--json", "--solver", self.z3, "--fn", "user_pkg_implies_runs_body", str(p), expected=10)
            self.assertEqual(json.loads(r.stdout)["status"], "failed", r.stdout)

    def test_regression_old_scope_and_stmt_trusted_premise_no_alloc(self) -> None:
        bad_cases = [
            (
                "old_inside_closure.kova",
                """package old_in_closure
import std.contracts.{old, forall_range}

@ensures(forall_range(0, 1, |i| x == old(x)))
fn f(mut x: i64) -> void {
    x = x + 1
}
""",
            ),
            (
                "old_non_entry_local.kova",
                """package old_non_entry
import std.contracts.{old}

@ensures(match x { v => old(v) == x })
fn f(x: i64) -> i64 {
    return x
}
""",
            ),
            (
                "stmt_trusted_premise_alloc.kova",
                """package stmt_tp_alloc
import std.collections.{Vec}

@pure
@no_suspend
fn alloc_helper(x: i64) -> bool {
    let mut v = Vec[i64].new()
    v.push(x)
    return v.len() > 0
}

fn f(x: i64) -> i64 {
    unsafe { @trusted_premise(alloc_helper(x), "allocating premise") }
    return x
}
""",
            ),
        ]
        for fname, src in bad_cases:
            with self.subTest(case=fname):
                p = self.write(fname, src)
                res = self.run_kova("check", str(p), expected=1)
                self.assertIn("E0988", res.stdout + res.stderr, res.stdout + res.stderr)

    def test_regression_no_alloc_forall_range_zero_heap_alloc_and_ghost_closure_erasure(self) -> None:
        # Blocker #6a: @no_alloc fn with capturing forall_range closure compiles with zero heap allocs & runs cleanly.
        p_no_alloc = self.write(
            "no_alloc_forall_rt.kova",
            """package no_alloc_forall_rt
import std.contracts.{forall_range}

@no_alloc
@requires(n >= 0 && n <= s.len() && forall_range(0, n, |i| s[i] >= 0))
pub fn sum_nonneg(s: []i64, n: i64) -> i64 {
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < n {
        acc = acc + s[i]
        i = i + 1
    }
    return acc
}

@test("no_alloc forall_range executes cleanly")
fn t() {
    let arr: [3]i64 = [1, 2, 3]
    let s: []i64 = arr[0..3]
    assert_eq(sum_nonneg(s, 3), 6)
}
""",
        )
        self.run_kova("test", str(p_no_alloc), expected=0)
        ll_res = self.run_kova("build", "--emit-llvm", str(p_no_alloc), expected=0)
        # Extract sum_nonneg LLVM IR definition and ensure zero keel_arena_alloc calls inside it!
        ll = ll_res.stdout
        if not ll.strip():
            # Some build modes write .ll to disk instead of stdout; check both.
            ll_files = list(self.dir.glob("*.ll"))
            if ll_files:
                ll = ll_files[0].read_text(encoding="utf-8", errors="replace")
        fn_idx = ll.find("sum_nonneg")
        self.assertNotEqual(fn_idx, -1, ll)
        fn_end = ll.find("\n}", fn_idx)
        fn_ir = ll[fn_idx:fn_end] if fn_end != -1 else ll[fn_idx:]
        self.assertNotIn("keel_arena_alloc", fn_ir, fn_ir)

        # Blocker #6b: ghost closure in @requires must be erased before CBPIR lowering and run cleanly.
        p_ghost = self.write(
            "ghost_forall_rt.kova",
            """package ghost_forall_rt
import std.contracts.{forall_range}
import std.contracts.axioms.{GhostSet}

@requires(forall_range(0, n, |i| GhostSet[i64].empty().contains(i)))
pub fn ghost_forall_fn(n: i64) -> i64 {
    return n
}

@test("ghost forall_range erased at runtime")
fn t() {
    assert_eq(ghost_forall_fn(5), 5)
}
""",
        )
        self.run_kova("test", str(p_ghost), expected=0)

    def test_regression_hir_fingerprint_hashes_closure_and_fn_ref(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed")
        # Blocker #8b: modifying closure body or fn_ref inside forall_range must change fn_hir_fingerprint.
        src_a = """package fp_closure
import std.contracts.{forall_range}

@pure
@no_alloc
@no_suspend
fn p1(v: i64) -> bool { return v >= 0 }

@pure
@no_alloc
@no_suspend
fn p2(v: i64) -> bool { return v >= 1 }

@requires(n >= 0 && n <= s.len() && n <= 100 && forall_range(0, n, |i| s[i] >= 0))
@ensures(res => res == n + 1)
pub fn check_closure(s: []i64, n: i64) -> i64 {
    return n + 1
}

@requires(n >= 0 && n <= 10 && forall_range(0, n, p1))
@ensures(res => res == n + 1)
pub fn check_fnref(n: i64) -> i64 {
    return n + 1
}
"""
        src_b = """package fp_closure
import std.contracts.{forall_range}

@pure
@no_alloc
@no_suspend
fn p1(v: i64) -> bool { return v >= 0 }

@pure
@no_alloc
@no_suspend
fn p2(v: i64) -> bool { return v >= 1 }

@requires(n >= 0 && n <= s.len() && n <= 100 && forall_range(0, n, |i| s[i] >= 1))
@ensures(res => res == n + 1)
pub fn check_closure(s: []i64, n: i64) -> i64 {
    return n + 1
}

@requires(n >= 0 && n <= 10 && forall_range(0, n, p2))
@ensures(res => res == n + 1)
pub fn check_fnref(n: i64) -> i64 {
    return n + 1
}
"""
        pa = self.write("fp_a.kova", src_a)
        pb = self.write("fp_b.kova", src_b)
        fa = self.dir / "facts_a.json"
        fb = self.dir / "facts_b.json"
        self.run_kova("verify", "--solver", self.z3, f"--emit-facts={fa}", str(pa), expected=0)
        self.run_kova("verify", "--solver", self.z3, f"--emit-facts={fb}", str(pb), expected=0)
        ja = json.loads(fa.read_text(encoding="utf-8"))
        jb = json.loads(fb.read_text(encoding="utf-8"))
        fps_a = {fn["function"]: fn["fn_hir_fingerprint"] for fn in ja.get("functions", [])}
        fps_b = {fn["function"]: fn["fn_hir_fingerprint"] for fn in jb.get("functions", [])}
        self.assertIn("check_closure", fps_a, ja)
        self.assertIn("check_closure", fps_b, jb)
        self.assertNotEqual(fps_a["check_closure"], fps_b["check_closure"])
        self.assertIn("check_fnref", fps_a, ja)
        self.assertIn("check_fnref", fps_b, jb)
        self.assertNotEqual(fps_a["check_fnref"], fps_b["check_fnref"])


if __name__ == "__main__":
    unittest.main()
