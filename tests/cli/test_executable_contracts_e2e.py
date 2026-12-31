#!/usr/bin/env python3
"""E2E tests for Kova executable typed contracts, P0 UB elimination, and Layer 2 BCE."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


class ExecutableContractsE2ETests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="kova-exec-contracts-")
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
            [str(COMPILER), *args],
            cwd=self.dir,
            env=self.env,
            text=True,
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

    def test_p0_rejects_syntax_and_type_errors_in_contracts(self):
        cases = [
            ("bad_req_syntax.kova", "@requires(x >= )\nfn f(x: i64) -> i64 { return x }\n", "E0891"),
            ("bad_ens_syntax.kova", "@ensures(result == )\nfn f(x: i64) -> i64 { return x }\n", "E0891"),
            ("bad_inv_syntax.kova", "@invariant(self.x >= )\nstruct S { x: i64 }\n", "E0891"),
            ("bad_req_nonbool.kova", "@requires(x)\nfn f(x: i64) -> i64 { return x }\n", "E0891"),
            ("bad_ens_nonbool.kova", "@ensures(result)\nfn f(x: i64) -> i64 { return x }\n", "E0891"),
            ("bad_inv_nonbool.kova", "@invariant(self.x)\nstruct S { x: i64 }\n", "E0891"),
            ("bad_req_ident.kova", "@requires(missing_var > 0)\nfn f(x: i64) -> i64 { return x }\n", "E0200"),
            ("bad_legacy_str.kova", '@requires("x > 0")\nfn f(x: i64) -> i64 { return x }\n', "E0891"),
            ("bad_legacy_expr.kova", '@ensures(expr: "result > 0")\nfn f(x: i64) -> i64 { return x }\n', "E0891"),
            ("bad_shadow.kova", "@ensures(result > 0)\nfn f(result: i64) -> i64 { return result }\n", "E0891"),
            ("bad_target.kova", "@requires(true)\nstruct S { x: i64 }\n", "E0801"),
            ("bad_inv_enum.kova", "@invariant(123)\nenum BadE { A }\n", "E0801"),
            ("bad_extern_contract.kova", '@requires(123)\nextern "C" fn bad_ext(x: i64) -> i64\n', "E0891"),
            ("bad_trait_contract.kova", "trait BadT {\n    @requires(x > 0)\n    fn m(self, x: i64) -> i64\n}\n", "E0891"),
        ]
        for fname, src, code in cases:
            with self.subTest(case=fname):
                p = self.write(fname, src)
                res = self.run_kova("check", str(p), expected=1)
                self.assertIn(code, res.stdout + res.stderr)

    def test_purity_rejects_impure_contract_operations(self):
        cases = [
            ("impure_call.kova", "fn side_effect(x: i64) -> bool { return x > 0 }\n@requires(side_effect(x))\nfn f(x: i64) -> i64 { return x }\n"),
            ("suspending_call.kova", "@pure\nfn may_susp(x: i64) -> bool { return x > 0 }\n@requires(may_susp(x))\nfn f(x: i64) -> i64 { return x }\n"),
            ("mut_arg.kova", "@pure\n@no_suspend\nfn takes_mut(mut x: i64) -> bool { return x > 0 }\n@requires(takes_mut(mut x))\nfn f(mut x: i64) -> i64 { return x }\n"),
            ("unsafe_expr.kova", "@requires(unsafe { x > 0 })\nfn f(x: i64) -> i64 { return x }\n"),
            ("block_stmt.kova", "@requires({ let y = x; y > 0 })\nfn f(x: i64) -> i64 { return x }\n"),
            ("move_pat.kova", "@ensures(match result { Some(move v) => v > 0, None => true })\nfn f(x: i64) -> Option[i64] { return Some(x) }\n"),
        ]
        for fname, src in cases:
            with self.subTest(case=fname):
                p = self.write(fname, src)
                res = self.run_kova("check", str(p), expected=1)
                self.assertIn("E0988", res.stdout + res.stderr)

    def test_retired_proves_and_complexity_rejected(self):
        for fname, ann in (
            ("retired_proves.kova", '@proves(fact: "foo")'),
            ("retired_complexity.kova", '@complexity(steps: "O(1)", max_allocs: 0)'),
        ):
            with self.subTest(case=fname):
                p = self.write(fname, f"{ann}\nfn f(x: i64) -> i64 {{ return x }}\n")
                res = self.run_kova("check", str(p), expected=1)
                self.assertIn("E0920", res.stdout + res.stderr)

    def test_runtime_trap_on_violated_requires_and_ensures(self):
        req_fail = self.write("req_fail.kova", """package req_fail
@requires(x > 0)
fn positive_only(x: i64) -> i64 { return x + 1 }

@test("violated requires traps")
fn t() {
    let _ = positive_only(-3)
}
""")
        res = self.run_kova("test", str(req_fail))
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("contract violation: @requires(x > 0)", combined)

        ens_fail = self.write("ens_fail.kova", """package ens_fail
@ensures(res => res >= 10)
fn broken_post(x: i64) -> i64 {
    if x == 0 {
        return 5
    }
    x
}

@test("violated ensures traps on early return")
fn t() {
    let _ = broken_post(0)
}
""")
        res2 = self.run_kova("test", str(ens_fail))
        self.assertNotEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        combined2 = res2.stdout + res2.stderr
        self.assertIn("contract violation: @ensures(res => res >= 10)", combined2)

        ens_tail_fail = self.write("ens_tail_fail.kova", """package ens_tail_fail
@ensures(result > 100)
fn broken_tail(x: i64) -> i64 {
    x + 1
}

@test("violated ensures traps on tail expr")
fn t() {
    let _ = broken_tail(5)
}
""")
        res3 = self.run_kova("test", str(ens_tail_fail))
        self.assertNotEqual(res3.returncode, 0, res3.stdout + res3.stderr)
        combined3 = res3.stdout + res3.stderr
        self.assertIn("contract violation: @ensures(result > 100)", combined3)

    def test_release_never_emits_unproved_llvm_assume_and_debug_bce_eliminates_bounds(self):
        src = self.write("bce_contract.kova", """package bce_contract

@requires(n > 0 && n <= s.len())
pub fn sum_checked(s: []i64, n: i64) -> i64 {
    let mut acc: i64 = 0
    for i in 0..n {
        acc += s[i]
    }
    return acc + s[n - 1]
}

fn main() -> i64 {
    let arr: []i64 = [1, 2, 3, 4]
    return sum_checked(arr, 4) - 14
}
""")
        # 1. Debug build emits checked @requires assertion and Layer 2 BCE eliminates inner-loop + s[n-1] bounds checks!
        dbg_stats = self.run_kova("check", str(src), "--prove-stats", expected=0)
        dbg_out = dbg_stats.stdout + dbg_stats.stderr
        m_dbg = re.search(r"bounds=(\d+)", dbg_out)
        self.assertIsNotNone(m_dbg, dbg_out)
        self.assertGreaterEqual(int(m_dbg.group(1)), 2, f"expected >=2 eliminated bounds checks after checked @requires: {dbg_out}")

        # 2. Release build must NEVER emit unproved llvm.assume for @requires,
        # must NOT emit contract traps, and MUST preserve slice bounds checks (zero UB)!
        rel_ir = self.run_kova("build", str(src), "--release", "--emit-llvm", expected=0)
        self.assertNotIn("contract violation", rel_ir.stdout)
        self.assertIn("slice index out of bounds", rel_ir.stdout)
        fn_start = rel_ir.stdout.find("@kova_fn_bce_contract__sum_checked")
        self.assertNotEqual(fn_start, -1, rel_ir.stdout)
        fn_end = rel_ir.stdout.find("\n}\n", fn_start)
        fn_ir = rel_ir.stdout[fn_start:fn_end]
        for line in fn_ir.splitlines():
            if "llvm.assume" in line:
                # Only PIR's proven slice-length >= 0 invariant on %s is permitted, never %n.
                self.assertNotIn("%n", line, fn_ir)
        self.assertIn("trap_with_kind(i32 2", fn_ir, fn_ir)

        # 3. Release binary runs cleanly and does NOT trap on @requires when bypassed safely.
        rel_out = self.dir / "bce_rel"
        self.run_kova("build", str(src), "--release", "-o", str(rel_out), expected=0)
        run_res = subprocess.run([str(rel_out)], capture_output=True, text=True, timeout=30)
        self.assertEqual(run_res.returncode, 0, run_res.stdout + run_res.stderr)

        # 4. Soundness: narrow-unsigned wrapping / cast-unwrapped negative offset MUST NOT be eliminated!
        narrow_src = self.write("bce_narrow_soundness.kova", """
fn narrow_u32(s: []i64, n: u32) -> i64 {
    if n >= 1 && builtin.to[i64](n) <= s.len() {
        return s[builtin.to[i64](n.wrapping_sub(2)) + 1]
    }
    return 0
}

fn narrow_u8(s: []i64, n: u8) -> i64 {
    if n >= 1 && builtin.to[i64](n) <= s.len() {
        return s[builtin.to[i64](n.wrapping_add(1)) - 2]
    }
    return 0
}

@requires(s.len() != 0)
fn last_elem(s: []i64) -> i64 {
    return s[s.len() - 1]
}

fn main() -> i64 {
    let arr: []i64 = [10, 20, 30]
    let _ = narrow_u32(arr, 3)
    let _ = narrow_u8(arr, 2)
    return last_elem(arr) - 30
}
""")
        narrow_stats = self.run_kova("check", str(narrow_src), "--prove-stats", expected=0)
        narrow_ir = self.run_kova("build", str(narrow_src), "--release", "--emit-llvm", expected=0)
        # Both narrow_u32 and narrow_u8 must retain bounds traps in LLVM IR.
        for fn_name in ("narrow_u32", "narrow_u8"):
            pos = narrow_ir.stdout.find(fn_name)
            self.assertNotEqual(pos, -1, narrow_ir.stdout)
            end = narrow_ir.stdout.find("\n}\n", pos)
            self.assertIn("trap_with_kind(i32 2", narrow_ir.stdout[pos:end], narrow_ir.stdout[pos:end])
        # last_elem's `s[s.len() - 1]` after checked `@requires(s.len() != 0)` IS safely eliminated in debug.
        m_last = re.search(r"bounds=(\d+)", narrow_stats.stdout + narrow_stats.stderr)
        self.assertIsNotNone(m_last, narrow_stats.stdout + narrow_stats.stderr)
        self.assertGreaterEqual(int(m_last.group(1)), 1, narrow_stats.stdout + narrow_stats.stderr)

    def test_try_early_return_checks_ensures_and_ci_governance_ratchet(self):
        # 1. Early return via `?` must still enforce @ensures.
        try_src = self.write("try_ensures_trap.kova", """
fn fail_opt() -> Option[i64] { return None }

@ensures(r => r.is_some())
fn must_succeed() -> Option[i64] {
    let v = fail_opt()?
    return Some(v + 1)
}

@test
fn t() {
    let _ = must_succeed()
}
""")
        res = self.run_kova("test", str(try_src), expected=None)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("contract violation: @ensures", res.stdout + res.stderr)

        # 2. --ci-governance allows legacy string -> typed contract migration,
        #    while rejecting typed @ensures weakening (E1905) and bare legacy strings (E0891).
        repo = self.dir / "gov_repo"
        repo.mkdir()
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
        git("init", "-q")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        f = repo / "contracts.kova"
        f.write_text(
            '@requires("x >= 0")\n@ensures("result >= 0")\nfn legacy_fn(x: i64) -> i64 { return x }\n'
            '@ensures(r => r >= 0 && r <= 10)\nfn typed_fn(x: i64) -> i64 { return if x < 0 { 0 } else if x > 10 { 10 } else { x } }\n'
            '@requires("" != s)\n@ensures("ok" == result)\nfn str_typed(s: String) -> String { return "ok" }\n',
            encoding="utf-8",
        )
        git("add", "contracts.kova")
        git("-c", "commit.gpgsign=false", "commit", "-qm", "base")
        git("update-ref", "refs/heads/origin/main", "HEAD")

        # Migrate legacy_fn to typed contracts while preserving typed_fn & str_typed -> PASS.
        f.write_text(
            '@requires(x >= 0)\n@ensures(result >= 0)\nfn legacy_fn(x: i64) -> i64 { return x }\n'
            '@ensures(r => r >= 0 && r <= 10)\nfn typed_fn(x: i64) -> i64 { return if x < 0 { 0 } else if x > 10 { 10 } else { x } }\n'
            '@requires("" != s)\n@ensures("ok" == result)\nfn str_typed(s: String) -> String { return "ok" }\n',
            encoding="utf-8",
        )
        ok_gov = subprocess.run(
            [str(COMPILER), "check", "--ci-governance", str(f)],
            cwd=str(repo), env=self.env, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(ok_gov.returncode, 0, ok_gov.stdout + ok_gov.stderr)

        # Weakening str_typed's string-leading typed @ensures MUST STILL fail with E1905 (not treated as legacy)!
        f.write_text(
            '@requires(x >= 0)\n@ensures(result >= 0)\nfn legacy_fn(x: i64) -> i64 { return x }\n'
            '@ensures(r => r >= 0 && r <= 10)\nfn typed_fn(x: i64) -> i64 { return if x < 0 { 0 } else if x > 10 { 10 } else { x } }\n'
            '@requires("" != s)\nfn str_typed(s: String) -> String { return "ok" }\n',
            encoding="utf-8",
        )
        bad_str_gov = subprocess.run(
            [str(COMPILER), "check", "--ci-governance", str(f)],
            cwd=str(repo), env=self.env, capture_output=True, text=True, timeout=90,
        )
        self.assertNotEqual(bad_str_gov.returncode, 0, bad_str_gov.stdout + bad_str_gov.stderr)
        self.assertIn("E1905", bad_str_gov.stdout + bad_str_gov.stderr)

        # Weakening typed_fn's @ensures -> E1905.
        f.write_text(
            '@requires(x >= 0)\n@ensures(result >= 0)\nfn legacy_fn(x: i64) -> i64 { return x }\n'
            '@ensures(r => r >= 0)\nfn typed_fn(x: i64) -> i64 { return if x < 0 { 0 } else if x > 10 { 10 } else { x } }\n',
            encoding="utf-8",
        )
        bad_gov = subprocess.run(
            [str(COMPILER), "check", "--ci-governance", str(f)],
            cwd=str(repo), env=self.env, capture_output=True, text=True, timeout=90,
        )
        self.assertNotEqual(bad_gov.returncode, 0, bad_gov.stdout + bad_gov.stderr)
        self.assertIn("E1905", bad_gov.stdout + bad_gov.stderr)

    def test_cross_package_generic_contracts_enforced(self):
        pkg_root = self.dir / "xpkg_contracts"
        (pkg_root / "mylib").mkdir(parents=True)
        (pkg_root / "mylib" / "mylib.kova").write_text("""package mylib

@requires(x > 0)
@ensures(r => r > x)
pub fn inc_pos[T](x: i64, _m: T) -> i64 {
    return x + 1
}

@ensures(r => r > 100)
pub fn broken_post[T](x: i64, _m: T) -> i64 {
    return x
}
""", encoding="utf-8")

        req_main = pkg_root / "req_trap_test.kova"
        req_main.write_text("""package app
import mylib.{inc_pos}

@test
fn t() {
    let _ = inc_pos[bool](-5, true)
}
""", encoding="utf-8")

        ens_main = pkg_root / "ens_trap_test.kova"
        ens_main.write_text("""package app
import mylib.{broken_post}

@test
fn t() {
    let _ = broken_post[bool](1, true)
}
""", encoding="utf-8")

        for share in ("1", "0"):
            env = {**self.env, "KOVA_SHARE_GENERICS": share}
            with self.subTest(share_generics=share, kind="requires"):
                r = subprocess.run(
                    [str(COMPILER), "test", str(req_main)],
                    cwd=str(pkg_root), env=env, capture_output=True, text=True, timeout=90,
                )
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("contract violation: @requires", r.stdout + r.stderr)
            with self.subTest(share_generics=share, kind="ensures"):
                r = subprocess.run(
                    [str(COMPILER), "test", str(ens_main)],
                    cwd=str(pkg_root), env=env, capture_output=True, text=True, timeout=90,
                )
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("contract violation: @ensures", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
