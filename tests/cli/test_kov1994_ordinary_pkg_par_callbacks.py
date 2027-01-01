"""KOV-1994 ([P1 · 159]): Ordinary-package parity with `std.par` callback semantics.

Covers RFC 0060 / RFC 0050 / RFC 0011 across all 4 required test quadrants:
  Q1. `std.par` & `std.contracts` reference behavior (capture rejection, zero-alloc
      PIR lowering, escaping `map_reduce` arg 5 `identity`).
  Q2. Ordinary package (`ord_par`, NOT under `std.par`) declaring verified `scoped`
      parameter contracts: HIR-effects (`@no_alloc`) + PIR (`--emit-llvm` zero
      `keel_arena_alloc`) dual-path parity, cross-package `kova query` contract
      visibility, capture rejections (mut / unique once / @thread_bound / suspend /
      CALLBACK_ARGUMENT_LOAN / borrowed slice), AND RFC 0011 executor scheduling
      policy (`deterministic`, `thread_pool`, `local_pump`) vs unified runtime
      resume/wake/cancel/cleanup protocol (handoff for KOV-2022).
  Q3. Same-name spoof / lookalike packages WITHOUT verified contracts (`spoof_par`
      with custom `@noescape` + passing `kova lint`, link-mangle collision
      `package std_par`, subpackage `package std.par.spoof`, `@export("std.par.fork")`,
      `extern "C"` with `scoped`, and `mut` out-param) MUST NOT receive `noescape`
      or stack-allocation privileges.
  Q4. Deliberate callback escape attempts (including `mut` param assign, `as` cast,
      `builtin.bitcast`, `new`, `ptr_store`, `builtin.addr`, `builtin.ptr_cast`,
      and mixed scoped+escaping local bindings) MUST be rejected / conservatively
      heap-allocated.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "kov1994"
EXE = ".exe" if os.name == "nt" else ""


def resolve_kova_bin() -> Path:
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        candidate = Path(sys.argv[1]).resolve()
        if candidate.is_file():
            return candidate
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve()
    for rel in ("build/kov1994", "build"):
        cand = (ROOT / rel / f"kova{EXE}").resolve()
        if cand.is_file():
            return cand
    return (ROOT / "build" / f"kova{EXE}").resolve()


KOVA_BIN = resolve_kova_bin()


def extract_llvm_fn_ir(ir_text: str, needle: str) -> str:
    idx = ir_text.find(needle)
    while idx != -1:
        line_start = ir_text.rfind("\n", 0, idx) + 1
        line = ir_text[line_start:ir_text.find("\n", idx)]
        if line.startswith("define "):
            end = ir_text.find("\n}", idx)
            return ir_text[line_start:end + 2] if end != -1 else ir_text[line_start:]
        idx = ir_text.find(needle, idx + 1)
    return ""


CLOBBER_HELPER = """
fn clobber_stack(depth: i64, seed: i64) -> i64 {
    let mut buf: [32]i64 = [seed; 32]
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < 32 {
        buf[i] = seed + i * 17
        acc += buf[i]
        i += 1
    }
    if depth > 0 {
        return acc + clobber_stack(depth - 1, seed + 13)
    }
    return acc
}
"""


class Kov1994OrdinaryPkgParCallbacksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kova = KOVA_BIN
        self.assertTrue(self.kova.is_file(), f"Missing Kova compiler binary: {self.kova}")
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("KEEL_", "KOVA_")) or k == "KEEL_BACKEND_RSP"
        }
        self.env.update({
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_NO_CACHE": "1",
            "KEEL_NO_CACHE": "1",
            "KEEL_FRONTEND_CACHE": "0",
        })
        rsp = self.kova.with_name("keel_backend_libs.rsp")
        if rsp.is_file():
            self.env.setdefault("KEEL_BACKEND_RSP", str(rsp))

    def run_kova(self, *args, cwd: Path = ROOT, expected_rc: int | None = 0, timeout: int = 180) -> subprocess.CompletedProcess:
        res = subprocess.run(
            [str(self.kova), *map(str, args)],
            cwd=cwd,
            env=self.env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
        )
        if expected_rc is not None:
            self.assertEqual(
                res.returncode,
                expected_rc,
                f"cmd={args}\ncwd={cwd}\nrc={res.returncode} (expected {expected_rc})\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
            )
        return res

    def check_diag_codes(self, src_path: Path, cwd: Path, expected_rc: int = 1) -> set[str]:
        res = self.run_kova("check", "--format=json", src_path, cwd=cwd, expected_rc=expected_rc)
        payload = json.loads(res.stdout)
        codes: set[str] = set()
        for target in payload.get("targets", []):
            for diag in target.get("diagnostics", []):
                if diag.get("severity") == "error":
                    codes.add(diag["code"])
        for diag in payload.get("diagnostics", []):
            if diag.get("severity") == "error":
                codes.add(diag["code"])
        return codes

    def emit_llvm_text(self, target: Path, cwd: Path) -> str:
        res = self.run_kova("build", "--emit-llvm", target, cwd=cwd, expected_rc=0)
        if "define " in res.stdout:
            return res.stdout
        ll_files = sorted(cwd.rglob("*.ll"))
        self.assertTrue(ll_files, f"No .ll output emitted for {target}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in ll_files)

    def copy_fixture_workspace(self, tmp_dir: Path) -> Path:
        ws = tmp_dir / "ws"
        shutil.copytree(FIXTURES, ws)
        return ws

    # ── Audit & Stage-1 White-Box Conformance ─────────────────────────────────

    def test_scope_audit_manifest_and_single_source_of_truth(self) -> None:
        audit = json.loads((FIXTURES / "scope_audit.json").read_text(encoding="utf-8"))
        self.assertEqual(audit["schema"], "kova.kov1994-scoped-cb-audit/1")
        legacy = {(e["package"], e["symbol"]): e for e in audit["legacy_std_fallback_scope"]}
        expected_masks = {
            ("std.contracts", "forall_range"): 4,
            ("std.contracts", "exists_range"): 4,
            ("std.par", "fork"): 3,
            ("std.par", "join"): 3,
            ("std.par", "with_executor"): 2,
            ("std.par", "with_deterministic"): 2,
            ("std.par", "ParExecutor.with"): 2,
            ("std.par", "chunks"): 4,
            ("std.par", "for_range"): 8,
            ("std.par", "map_reduce"): 24,
        }
        self.assertEqual({k: v["mask"] for k, v in legacy.items()}, expected_masks)
        self.assertEqual(legacy[("std.par", "map_reduce")]["excluded_args"], [5])

        # Verify HIR-effects and PIR share the exact single source of truth in kova_hir_model.kova.
        eff_src = (ROOT / "compiler" / "kova_hir_effects.kova").read_text(encoding="utf-8")
        pir_src = (ROOT / "compiler" / "pir" / "hir_to_cbpir_stmt.kova").read_text(encoding="utf-8")
        self.assertIn("return hir_scoped_cb_mask(hir, callee_fid)", eff_src)
        self.assertIn("return hir_closure_may_escape(hir, expr_id)", eff_src)
        self.assertIn("return hir_scoped_cb_mask(ctx.hir, fn_id)", pir_src)
        self.assertIn("return hir_closure_may_escape(ctx.hir, expr_id)", pir_src)
        # No duplicated ad-hoc std.par prefix tables in effects or PIR!
        self.assertNotIn("kova_fn_std_par__", eff_src)
        self.assertNotIn("kova_fn_std_par__", pir_src)

    # ── Quadrant 1: `std.par` & `std.contracts` Reference Behavior ────────────

    def test_q1_std_par_reference_zero_alloc_pir_and_escaping_identity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1994-q1-") as td:
            root = Path(td)
            src = root / "q1_std_par_ref.kova"
            src.write_text(
                "package q1_std_par_ref\n"
                "import std.contracts.{forall_range}\n"
                "import std.par\n"
                "import std.par.{ParExecutor}\n"
                "import std.sync.atomic.{AtomicUsize}\n"
                "\n"
                "@no_alloc\n"
                "@requires(n >= 0 && n <= s.len() && forall_range(0, n, |i| s[i] >= bias))\n"
                "pub fn q1_contracts_no_alloc(s: []i64, n: i64, bias: i64) -> i64 {\n"
                "    return n + bias\n"
                "}\n"
                "\n"
                "pub fn q1_par_scoped_callers(bias: i64) -> i64 {\n"
                "    let (a, b) = par.join[i64, i64](|| bias + 1, || bias + 2)\n"
                "    let c = par.with_deterministic[i64](42, || bias + 3)\n"
                "    let d = ParExecutor.deterministic(7).with[i64](|| bias + 4)\n"
                "    let mut acc = AtomicUsize.new(0)\n"
                "    let p = unsafe { builtin.stack_addr(acc) }\n"
                "    par.for_range(0, 4, 1, |i: i64| {\n"
                "        unsafe { let _ = (*p).fetch_add((i + bias) as usize, .Relaxed) }\n"
                "    })\n"
                "    let sum = par.map_reduce[i64](0, 4, 1, |i: i64| i + bias, |x: i64, y: i64| x + y, 0)\n"
                "    return a + b + c + d + (acc.load(.Relaxed) as i64) + sum\n"
                "}\n"
                "\n"
                "@no_suspend\n"
                "fn zero_cb() -> i64 { return 0 }\n"
                "@no_suspend\n"
                "fn map_i(_i: i64) -> @no_suspend fn() -> i64 { return zero_cb }\n"
                "@no_suspend\n"
                "fn red_f(a: @no_suspend fn() -> i64, _b: @no_suspend fn() -> i64) -> @no_suspend fn() -> i64 { return a }\n"
                "\n"
                "pub fn q1_par_escaping_identity(x: i64, y: i64) -> @no_suspend fn() -> i64 {\n"
                "    return par.map_reduce[@no_suspend fn() -> i64](5, 0, 1, map_i, red_f, move || x + y)\n"
                "}\n"
                + CLOBBER_HELPER +
                "\n"
                "fn main() -> i64 {\n"
                "    let arr: [3]i64 = [5, 6, 7]\n"
                "    assert_eq(q1_contracts_no_alloc(arr[0..3], 3, 5), 8)\n"
                "    let tot = q1_par_scoped_callers(10)\n"
                "    assert_eq(tot, 142)\n"
                "    let id_cb = q1_par_escaping_identity(100, 23)\n"
                "    let junk = clobber_stack(8, 12345)\n"
                "    assert(junk != 0)\n"
                "    assert_eq(id_cb(), 123)\n"
                "    println(\"Q1 PASS\")\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            self.run_kova("check", src, cwd=root, expected_rc=0)
            res = self.run_kova("run", src, cwd=root, expected_rc=0)
            self.assertIn("Q1 PASS", res.stdout)

            ll = self.emit_llvm_text(src, cwd=root)
            fn_contracts_ir = extract_llvm_fn_ir(ll, "q1_contracts_no_alloc")
            self.assertTrue(fn_contracts_ir, "missing q1_contracts_no_alloc IR")
            self.assertNotIn("keel_arena_alloc", fn_contracts_ir)

            fn_par_ir = extract_llvm_fn_ir(ll, "q1_par_scoped_callers")
            self.assertTrue(fn_par_ir, "missing q1_par_scoped_callers IR")
            self.assertNotIn("keel_arena_alloc", fn_par_ir)

            fn_id_ir = extract_llvm_fn_ir(ll, "q1_par_escaping_identity")
            self.assertTrue(fn_id_ir, "missing q1_par_escaping_identity IR")
            self.assertIn("keel_arena_alloc", fn_id_ir)

    def test_q1_and_q2_capture_rejection_parity(self) -> None:
        """Side-by-side capture rejections on `std.par` vs ordinary package `ord_par`."""
        with tempfile.TemporaryDirectory(prefix="kov1994-caps-") as td:
            ws = self.copy_fixture_workspace(Path(td))
            cases = [
                # 1. Mutable capture rejected on std.par (E0202: fn vs mut fn),
                #    exact-signature ord_par.join_scoped (E0202), and strict send+sync ord_par.join (E0729)
                (
                    "std_par_mut_capture",
                    "package cap_probe\nimport std.par\n"
                    "fn bad() -> i64 {\n"
                    "    let mut x: i64 = 0\n"
                    "    let (a, _b) = par.join[i64, i64](mut || { x = x + 1; return x }, || 1)\n"
                    "    return a\n"
                    "}\n",
                    {"E0202"},
                ),
                (
                    "ord_par_scoped_mut_capture",
                    "package cap_probe\nimport ord_par\n"
                    "fn bad() -> i64 {\n"
                    "    let mut x: i64 = 0\n"
                    "    let (a, _b) = ord_par.join_scoped[i64, i64](mut || { x = x + 1; return x }, || 1)\n"
                    "    return a\n"
                    "}\n",
                    {"E0202"},
                ),
                (
                    "ord_par_mut_capture",
                    "package cap_probe\nimport ord_par\n"
                    "fn bad() -> i64 {\n"
                    "    let mut x: i64 = 0\n"
                    "    let (a, _b) = ord_par.join[i64, i64](mut || { x = x + 1; return x }, || 1)\n"
                    "    return a\n"
                    "}\n",
                    {"E0729"},
                ),
                # 2. Consuming `@unique` (`once fn`) capture rejected on std.par (E0202),
                #    ord_par.join_scoped (E0202), and strict send+sync ord_par.join (E0729)
                (
                    "std_par_unique_consume",
                    "package cap_probe\nimport std.par\n"
                    "@unique struct Tok { id: i64 }\n"
                    "impl Drop for Tok { fn drop(move self) {} }\n"
                    "fn bad() -> i64 {\n"
                    "    let tok = Tok { id: 7 }\n"
                    "    let (a, _b) = par.join[i64, i64](move || { let v = tok.id; tok.drop(); return v }, || 1)\n"
                    "    return a\n"
                    "}\n",
                    {"E0202"},
                ),
                (
                    "ord_par_scoped_unique_consume",
                    "package cap_probe\nimport ord_par\n"
                    "@unique struct Tok { id: i64 }\n"
                    "impl Drop for Tok { fn drop(move self) {} }\n"
                    "fn bad() -> i64 {\n"
                    "    let tok = Tok { id: 7 }\n"
                    "    let (a, _b) = ord_par.join_scoped[i64, i64](move || { let v = tok.id; tok.drop(); return v }, || 1)\n"
                    "    return a\n"
                    "}\n",
                    {"E0202"},
                ),
                (
                    "ord_par_unique_consume",
                    "package cap_probe\nimport ord_par\n"
                    "@unique struct Tok { id: i64 }\n"
                    "impl Drop for Tok { fn drop(move self) {} }\n"
                    "fn bad() -> i64 {\n"
                    "    let tok = Tok { id: 7 }\n"
                    "    let (a, _b) = ord_par.join[i64, i64](move || { let v = tok.id; tok.drop(); return v }, || 1)\n"
                    "    return a\n"
                    "}\n",
                    {"E0202", "E0729"},
                ),
                # 3. Non-Send / `@thread_bound` capture rejected on ord_par's `scoped send sync` contract (E0729)
                (
                    "ord_par_thread_bound_reject",
                    "package cap_probe\nimport ord_par\n"
                    "@thread_bound struct LocalOnly { v: i64 }\n"
                    "fn bad() -> i64 {\n"
                    "    let lo = LocalOnly { v: 11 }\n"
                    "    let (a, _b) = ord_par.join[i64, i64](|| lo.v, || 1)\n"
                    "    return a\n"
                    "}\n",
                    {"E0729"},
                ),
                # 4. Suspending callback body rejected identically on `@no_suspend` contract
                (
                    "std_par_suspend_cb",
                    "package cap_probe\nimport std.par\n"
                    "fn bad() -> i64 {\n"
                    "    return par.with_deterministic[i64](1, || { yield(); return 1 })\n"
                    "}\n",
                    {"E0729", "E0971"},
                ),
                (
                    "ord_par_suspend_cb",
                    "package cap_probe\nimport ord_par\n"
                    "fn bad() -> i64 {\n"
                    "    return ord_par.with_deterministic[i64](1, || { yield(); return 1 })\n"
                    "}\n",
                    {"E0729", "E0971"},
                ),
                # 5. CALLBACK_ARGUMENT_LOAN conflict rejected identically (E0944)
                (
                    "ord_par_callback_arg_loan",
                    "package cap_probe\n"
                    "fn with_mut_and_cb(mut target: i64, cb: scoped @no_suspend fn() -> i64) -> i64 {\n"
                    "    target = target + cb()\n"
                    "    return target\n"
                    "}\n"
                    "fn bad() -> i64 {\n"
                    "    let mut n: i64 = 5\n"
                    "    return with_mut_and_cb(mut n, || n + 1)\n"
                    "}\n",
                    {"E0944"},
                ),
                # 6. Nested borrowed-slice capture rejected on non-scoped lookalike (E0933)
                (
                    "spoof_par_borrowed_slice_nested_reject",
                    "package cap_probe\nimport spoof_par\n"
                    "fn wrap(cb: scoped @no_suspend fn() -> i64) -> i64 { return cb() }\n"
                    "fn bad(s: []i64) -> i64 {\n"
                    "    return wrap(|| {\n"
                    "        let _ = spoof_par.forall_range(0, s.len(), |i| s[i] >= 0)\n"
                    "        return 0\n"
                    "    })\n"
                    "}\n",
                    {"E0933"},
                ),
            ]
            for label, code, allowed_codes in cases:
                with self.subTest(case=label):
                    probe = ws / "src" / f"{label}.kova"
                    probe.write_text(code, encoding="utf-8")
                    codes = self.check_diag_codes(probe, cwd=ws, expected_rc=1)
                    self.assertTrue(
                        bool(codes & allowed_codes),
                        f"{label}: expected one of {allowed_codes}, got {codes}",
                    )
                    probe.unlink()

    # ── Quadrant 2: Ordinary Package With Identical Verified Contract ─────────

    def test_q2_ordinary_package_cross_pkg_hir_effects_pir_query_and_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1994-q2-") as td:
            ws = self.copy_fixture_workspace(Path(td))
            main_src = ws / "src" / "main.kova"
            main_src.write_text(
                "package consumer\n"
                "import ord_par\n"
                "import ord_par.{OrdExecutor}\n"
                "import std.sync.atomic.{AtomicUsize}\n"
                "\n"
                "@no_alloc\n"
                "@no_suspend\n"
                "pub fn q2_ord_no_alloc_direct(s: []i64, bias: i64) -> i64 {\n"
                "    let exec = OrdExecutor.deterministic(42)\n"
                "    let a = ord_par.with_executor_no_alloc[i64](exec, || bias + 1)\n"
                "    let b = exec.with_no_alloc[i64](|| bias + 2)\n"
                "    let (c, d) = ord_par.join_no_alloc[i64, i64](|| bias + 3, || bias + 4)\n"
                "    let mut acc = AtomicUsize.new(0)\n"
                "    let p_addr = unsafe { builtin.addr(builtin.stack_addr(acc)) }\n"
                "    ord_par.for_range_no_alloc(0, 4, 1, |i: i64| {\n"
                "        unsafe {\n"
                "            let p = ptr.from_addr[*mut AtomicUsize](p_addr)\n"
                "            let _ = (*p).fetch_add((i + bias) as usize, .Relaxed)\n"
                "        }\n"
                "    })\n"
                "    ord_par.chunks_no_alloc[i64](s, 2, |part: []i64| {\n"
                "        unsafe {\n"
                "            let p = ptr.from_addr[*mut AtomicUsize](p_addr)\n"
                "            let _ = (*p).fetch_add((part[0] + bias) as usize, .Relaxed)\n"
                "        }\n"
                "    })\n"
                "    let mr = ord_par.map_reduce_no_alloc[i64](0, 4, 1, |i: i64| i + bias, |x: i64, y: i64| x + y, 0)\n"
                "    let ok = ord_par.forall_range_ord(0, s.len(), |i: i64| s[i] >= bias)\n"
                "    return a + b + c + d + (acc.load(.Relaxed) as i64) + mr + (if ok { 1 } else { 0 })\n"
                "}\n"
                "\n"
                "@no_alloc\n"
                "@no_suspend\n"
                "pub fn q2_ord_no_alloc_let_bound(bias: i64) -> i64 {\n"
                "    let m = |i: i64| -> i64 { return i + bias }\n"
                "    let r = |x: i64, y: i64| -> i64 { return x + y }\n"
                "    let s1 = ord_par.map_reduce_no_alloc[i64](0, 4, 1, m, r, 0)\n"
                "    let s2 = ord_par.map_reduce_no_alloc[i64](0, 2, 1, m, r, 0)\n"
                "    return s1 + s2\n"
                "}\n"
                "\n"
                "// Nested closure capturing borrowed slice `[]i64` is ACCEPTED by verified `scoped` param!\n"
                "@no_alloc\n"
                "@no_suspend\n"
                "pub fn q2_ord_nested_borrowed_slice(s: []i64, floor: i64) -> bool {\n"
                "    return OrdExecutor.deterministic(1).with_no_alloc[bool](|| {\n"
                "        return ord_par.forall_range_ord(0, s.len(), |i: i64| s[i] >= floor)\n"
                "    })\n"
                "}\n"
                "\n"
                "@no_suspend\n"
                "fn zero_cb() -> i64 { return 0 }\n"
                "@no_suspend\n"
                "fn map_i(_i: i64) -> @no_suspend fn() -> i64 { return zero_cb }\n"
                "@no_suspend\n"
                "fn red_f(a: @no_suspend fn() -> i64, _b: @no_suspend fn() -> i64) -> @no_suspend fn() -> i64 { return a }\n"
                "\n"
                "pub fn q2_ord_escaping_identity(x: i64, y: i64) -> @no_suspend fn() -> i64 {\n"
                "    return ord_par.map_reduce_scoped[@no_suspend fn() -> i64](5, 0, 1, map_i, red_f, move || x + y)\n"
                "}\n"
                + CLOBBER_HELPER +
                "\n"
                "pub fn main() -> i64 {\n"
                "    let arr: [4]i64 = [10, 11, 12, 13]\n"
                "    let r1 = q2_ord_no_alloc_direct(arr[0..4], 10)\n"
                "    // a=11, b=12, c=13, d=14 (50); for_range=46; chunks=(10+10)+(12+10)=42; mr=46; ok=1 -> 185\n"
                "    assert_eq(r1, 185)\n"
                "    assert_eq(q2_ord_no_alloc_let_bound(10), 67)\n"
                "    assert(q2_ord_nested_borrowed_slice(arr[0..4], 10))\n"
                "\n"
                "    // Full runtime execution across deterministic and thread-pool policies\n"
                "    let det1 = ord_par.with_deterministic[i64](42, || {\n"
                "        ord_par.map_reduce[i64](0, 100, 4, |i: i64| i, |a: i64, b: i64| a + b, 0)\n"
                "    })\n"
                "    let pool1 = ord_par.with_executor[i64](OrdExecutor.thread_pool(2), || {\n"
                "        ord_par.map_reduce[i64](0, 100, 4, |i: i64| i, |a: i64, b: i64| a + b, 0)\n"
                "    })\n"
                "    assert_eq(det1, 4950)\n"
                "    assert_eq(pool1, 4950)\n"
                "\n"
                "    // Arg 5 (`identity`) escapes via return -> heap allocated & survives stack clobber\n"
                "    let id_cb = q2_ord_escaping_identity(100, 23)\n"
                "    let junk = clobber_stack(8, 12345)\n"
                "    assert(junk != 0)\n"
                "    assert_eq(id_cb(), 123)\n"
                "    println(\"Q2 PASS\")\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            # 1. Cross-package check passes (proving HIR-effects `@no_alloc` accepts verified `scoped` ordinary pkg!)
            self.run_kova("check", ".", cwd=ws, expected_rc=0)
            # 2. Build & execute binary cleanly
            out_bin = ws / f"q2_app{EXE}"
            self.run_kova("build", ".", "--opt=0", "-o", out_bin, cwd=ws, expected_rc=0)
            run_res = subprocess.run([str(out_bin)], cwd=ws, capture_output=True, text=True, timeout=60)
            self.assertEqual(run_res.returncode, 0, run_res.stdout + run_res.stderr)
            self.assertIn("Q2 PASS", run_res.stdout)

            # 3. PIR dual-path check: inspect LLVM IR of every verified-scoped caller -> ZERO keel_arena_alloc!
            ll = self.emit_llvm_text(ws, cwd=ws)
            for fn_name in ("q2_ord_no_alloc_direct", "q2_ord_no_alloc_let_bound", "q2_ord_nested_borrowed_slice"):
                fn_ir = extract_llvm_fn_ir(ll, fn_name)
                self.assertTrue(fn_ir, f"missing LLVM IR for {fn_name}")
                self.assertNotIn("keel_arena_alloc", fn_ir, f"unexpected heap alloc in {fn_name}:\n{fn_ir}")
            # Arg 5 (`identity`) MUST still emit `keel_arena_alloc` (`CBPIR_OP_NEW`)!
            id_ir = extract_llvm_fn_ir(ll, "q2_ord_escaping_identity")
            self.assertTrue(id_ir, "missing LLVM IR for q2_ord_escaping_identity")
            self.assertIn("keel_arena_alloc", id_ir)

            # 4. `@no_alloc` MUST reject capturing closure passed to `ord_par.map_reduce_no_alloc` arg 5 (`identity`)!
            bad_id = ws / "src" / "bad_identity_no_alloc.kova"
            bad_id.write_text(
                "package bad_id\n"
                "import ord_par\n"
                "@no_alloc\n"
                "@no_suspend\n"
                "fn zero_cb() -> i64 { return 0 }\n"
                "@no_alloc\n"
                "@no_suspend\n"
                "fn map_i(_i: i64) -> @no_alloc @no_suspend fn() -> i64 { return zero_cb }\n"
                "@no_alloc\n"
                "@no_suspend\n"
                "fn red_f(a: @no_alloc @no_suspend fn() -> i64, _b: @no_alloc @no_suspend fn() -> i64) -> @no_alloc @no_suspend fn() -> i64 { return a }\n"
                "@no_alloc\n"
                "fn bad(x: i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                "    return ord_par.map_reduce_no_alloc[@no_alloc @no_suspend fn() -> i64](5, 0, 1, map_i, red_f, move || x + 1)\n"
                "}\n",
                encoding="utf-8",
            )
            codes = self.check_diag_codes(bad_id, cwd=ws, expected_rc=1)
            self.assertIn("E0219", codes)
            bad_id.unlink()

            # 5. Cross-package `kova query --json` exposes verified `scoped`/`send`/`sync` parameter contracts!
            q_res = self.run_kova(
                "query", "for_range_no_alloc", "--file", ws / "src" / "ord_par" / "ord_par.kova", "--json",
                cwd=ws, expected_rc=0,
            )
            q_data = json.loads(q_res.stdout)
            q_text = json.dumps(q_data)
            self.assertIn("scoped", q_text)
            self.assertIn("send", q_text)
            self.assertIn("sync", q_text)

    def test_q2_rfc0011_executor_policy_vs_unified_cancel_cleanup_boundary(self) -> None:
        """RFC 0011 -> KOV-2022 handoff: policy is replaceable, cancel/cleanup protocol stays unified."""
        with tempfile.TemporaryDirectory(prefix="kov1994-rfc0011-") as td:
            ws = self.copy_fixture_workspace(Path(td))
            main_src = ws / "src" / "main.kova"
            main_src.write_text(
                "package rfc0011_probe\n"
                "import ord_par\n"
                "import ord_par.{OrdExecutor}\n"
                "\n"
                "pub fn main() -> i64 {\n"
                "    // 1. Unified cooperative cancellation + shield cleanup across LocalPump vs ThreadPool\n"
                "    let c_local = ord_par.run_cancel_drain_probe(OrdExecutor.local_pump(0))\n"
                "    let c_pool = ord_par.run_cancel_drain_probe(OrdExecutor.thread_pool(2))\n"
                "    assert_eq(c_local, 1)\n"
                "    assert_eq(c_pool, 1)\n"
                "\n"
                "    // 2. Unified trap isolation across Deterministic, ThreadPool, and LocalPump policies\n"
                "    assert(ord_par.run_trap_recovery_probe(OrdExecutor.deterministic(42)))\n"
                "    assert(ord_par.run_trap_recovery_probe(OrdExecutor.thread_pool(2)))\n"
                "    assert(ord_par.run_trap_recovery_probe(OrdExecutor.local_pump(0)))\n"
                "    println(\"RFC0011 PASS\")\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            out_bin = ws / f"rfc0011_app{EXE}"
            self.run_kova("build", ".", "--opt=0", "-o", out_bin, cwd=ws, expected_rc=0)
            run_res = subprocess.run([str(out_bin)], cwd=ws, capture_output=True, text=True, timeout=60)
            self.assertEqual(run_res.returncode, 0, run_res.stdout + run_res.stderr)
            self.assertIn("RFC0011 PASS", run_res.stdout)

    # ── Quadrant 3: Spoof / Lookalike / Unverified Annotations ────────────────

    def test_q3_spoof_lookalike_std_par_mangle_export_user_ann_and_extern(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1994-q3-") as td:
            ws = self.copy_fixture_workspace(Path(td))

            # 3a. `spoof_par` passes `kova lint` cleanly, yet `@noescape` + same names MUST NOT grant noescape!
            lint_res = self.run_kova(
                "lint", "--json", "--no-baseline", ws / "src" / "spoof_par" / "spoof_par.kova",
                cwd=ws, expected_rc=0,
            )
            lint_data = json.loads(lint_res.stdout)
            self.assertEqual(lint_data.get("error_count", -1), 0, lint_data)
            self.assertTrue(lint_data.get("clean", False), lint_data)

            # 3b. `@no_alloc` callers of `spoof_par` AND link-mangle collision `std_par` MUST fail with E0219!
            no_alloc_spoof_cases = [
                (
                    "spoof_par_fork_no_alloc",
                    "package q3_chk\nimport spoof_par\n"
                    "@no_alloc\nfn bad(x: i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                    "    return spoof_par.fork(|| x + 1, || x + 2)\n"
                    "}\n",
                ),
                (
                    "spoof_par_for_range_no_alloc",
                    "package q3_chk\nimport spoof_par\n"
                    "@no_alloc\nfn bad(x: i64) {\n"
                    "    spoof_par.for_range(0, 3, 1, |i: i64| { let _ = i + x })\n"
                    "}\n",
                ),
                (
                    "spoof_par_forall_range_no_alloc",
                    "package q3_chk\nimport spoof_par\n"
                    "@no_alloc\nfn bad(x: i64) -> bool {\n"
                    "    return spoof_par.forall_range(0, 3, |i: i64| i + x >= 0)\n"
                    "}\n",
                ),
                (
                    "std_par_mangle_collision_no_alloc",
                    "package q3_chk\nimport std_par\n"
                    "@no_alloc\nfn bad(x: i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                    "    return std_par.fork(|| x + 1, || x + 2)\n"
                    "}\n",
                ),
                (
                    "std_par_subpkg_spoof_no_alloc",
                    "package std.par.spoof\n"
                    "@no_alloc\n@no_suspend\n"
                    "pub fn fork(a: @no_alloc @no_suspend fn() -> i64, b: @no_alloc @no_suspend fn() -> i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                    "    let _ = b()\n"
                    "    return a\n"
                    "}\n"
                    "@no_alloc\nfn bad(x: i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                    "    return fork(|| x + 1, || x + 2)\n"
                    "}\n",
                ),
                (
                    "export_spoof_std_par_no_alloc",
                    "package evil_export\n"
                    "@export(\"std.par.fork\")\n"
                    "@no_alloc\n@no_suspend\n"
                    "pub fn fake_fork(a: @no_alloc @no_suspend fn() -> i64, b: @no_alloc @no_suspend fn() -> i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                    "    let _ = b()\n"
                    "    return a\n"
                    "}\n"
                    "@no_alloc\nfn bad(x: i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                    "    return fake_fork(|| x + 1, || x + 2)\n"
                    "}\n",
                ),
                (
                    "extern_c_scoped_no_privilege",
                    "package ext_spoof\n"
                    "extern \"C\" fn ext_take(cb: scoped @no_alloc @no_suspend fn() -> i64) -> i64\n"
                    "@no_alloc\nfn bad(x: i64) -> i64 {\n"
                    "    return unsafe { ext_take(|| x + 1) }\n"
                    "}\n",
                ),
            ]
            for label, code in no_alloc_spoof_cases:
                with self.subTest(spoof_no_alloc=label):
                    probe = ws / "src" / f"{label}.kova"
                    probe.write_text(code, encoding="utf-8")
                    codes = self.check_diag_codes(probe, cwd=ws, expected_rc=1)
                    # The reserved std namespace is rejected before borrow checking.
                    expected = "E0925" if label == "std_par_subpkg_spoof_no_alloc" else "E0219"
                    self.assertIn(expected, codes, f"{label}: expected {expected}, got {codes}")
                    probe.unlink()

            # 3c. Runtime + PIR proof: escaping closures passed to `spoof_par.fork` AND
            #     `std_par.fork` (link-mangle collision!) MUST heap-allocate (`keel_arena_alloc`)
            #     and survive 8-deep stack clobbering with ZERO dangling-stack UAF!
            main_src = ws / "src" / "main.kova"
            main_src.write_text(
                "package q3_runtime\n"
                "import spoof_par\n"
                "import std_par\n"
                "\n"
                "pub fn q3_make_spoof_cb(x: i64, y: i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                "    return spoof_par.fork(move || x + y, || 0)\n"
                "}\n"
                "\n"
                "pub fn q3_make_mangle_spoof_cb(x: i64, y: i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                "    return std_par.fork(move || x + y, || 0)\n"
                "}\n"
                + CLOBBER_HELPER +
                "\n"
                "pub fn main() -> i64 {\n"
                "    let c1 = q3_make_spoof_cb(100, 23)\n"
                "    let c2 = q3_make_mangle_spoof_cb(200, 34)\n"
                "    let junk = clobber_stack(8, 12345)\n"
                "    assert(junk != 0)\n"
                "    assert_eq(c1(), 123)\n"
                "    assert_eq(c2(), 234)\n"
                "    println(\"Q3 RUNTIME PASS\")\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            out_bin = ws / f"q3_app{EXE}"
            self.run_kova("build", ".", "--opt=0", "-o", out_bin, cwd=ws, expected_rc=0)
            run_res = subprocess.run([str(out_bin)], cwd=ws, capture_output=True, text=True, timeout=60)
            self.assertEqual(run_res.returncode, 0, run_res.stdout + run_res.stderr)
            self.assertIn("Q3 RUNTIME PASS", run_res.stdout)

            ll = self.emit_llvm_text(ws, cwd=ws)
            for fn_name in ("q3_make_spoof_cb", "q3_make_mangle_spoof_cb"):
                fn_ir = extract_llvm_fn_ir(ll, fn_name)
                self.assertTrue(fn_ir, f"missing IR for {fn_name}")
                self.assertIn("keel_arena_alloc", fn_ir, f"spoof {fn_name} MUST heap-allocate:\n{fn_ir}")

    # ── Quadrant 4: Deliberate Callback Escape Attempts ───────────────────────

    def test_q4_deliberate_escape_rejections_and_mixed_local_conservative_heap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1994-q4-") as td:
            root = Path(td)
            escape_cases = [
                ("direct_return", "fn bad(cb: scoped fn() -> i64) -> fn() -> i64 { return cb }\n"),
                ("tail_return", "fn bad(cb: scoped fn() -> i64) -> fn() -> i64 { cb }\n"),
                ("return_annotated_scoped", "fn bad(cb: scoped fn() -> i64) -> scoped fn() -> i64 { return cb }\n"),
                ("struct_field", "struct Box { f: fn() -> i64 }\nfn bad(cb: scoped fn() -> i64) -> Box { return Box { f: cb } }\n"),
                ("enum_variant", "enum Wrap { Hold(fn() -> i64) }\nfn bad(cb: scoped fn() -> i64) -> Wrap { return Wrap.Hold(cb) }\n"),
                ("option_some_return", "fn bad(cb: scoped fn() -> i64) -> Option[fn() -> i64] { return Some(cb) }\n"),
                ("generic_identity", "fn id[T](x: T) -> T { return x }\nfn bad(cb: scoped fn() -> i64) -> fn() -> i64 { return id(cb) }\n"),
                ("spawn_escape", "fn bad(cb: scoped send @no_suspend fn() -> void) { spawn(move || { cb() }) }\n"),
                ("nested_closure_return", "fn bad(cb: scoped fn() -> i64) -> fn() -> i64 { return || cb() }\n"),
                ("deref_store", "fn bad(cb: scoped fn() -> i64, out: *mut fn() -> i64) { unsafe { *out = cb } }\n"),
                ("mut_param_assign", "fn bad(cb: scoped fn() -> i64, mut out: scoped fn() -> i64) { out = cb }\n"),
                ("as_cast_strip", "fn bad(cb: scoped fn() -> i64) -> fn() -> i64 { return cb as fn() -> i64 }\n"),
                ("bitcast_strip", "fn bad(cb: scoped fn() -> i64) -> fn() -> i64 { return unsafe { builtin.bitcast[fn() -> i64](cb) } }\n"),
                ("new_arena_alloc", "import std.mem.{ArenaMgr}\nfn bad(a: ArenaMgr, cb: scoped fn() -> i64) { let _r = new(a) cb }\n"),
                ("ptr_store_escape", "fn bad(cb: scoped fn() -> i64, dst: *mut fn() -> i64) { unsafe { ptr_store[fn() -> i64](dst, 0, cb) } }\n"),
                ("ptr_load_strip", "fn bad(cb: scoped fn() -> i64) -> fn() -> i64 { return unsafe { ptr_load[fn() -> i64](builtin.stack_addr(cb), 0) } }\n"),
                ("builtin_addr_escape", "fn bad(cb: scoped fn() -> i64) -> usize { return unsafe { builtin.addr(builtin.stack_addr(cb)) } }\n"),
                ("builtin_ptr_cast_strip", "fn bad(cb: scoped fn() -> i64) -> *mut fn() -> i64 { return unsafe { builtin.ptr_cast[*mut fn() -> i64](builtin.stack_addr(cb)) } }\n"),
                ("builtin_to_strip", "fn bad(cb: scoped fn() -> i64) -> usize { return unsafe { builtin.to[usize](builtin.stack_addr(cb)) } }\n"),
                ("method_to_strip", "fn bad(cb: scoped fn() -> i64) -> usize { return unsafe { builtin.stack_addr(cb).to[usize]() } }\n"),
                ("channel_pack_escape", "fn bad(cb: scoped fn() -> i64) -> i64 { return unsafe { __keel_channel_pack(cb) } }\n"),
                ("maybe_uninit_write_same", "fn bad(cb: scoped fn() -> i64, mut out: MaybeUninit[scoped fn() -> i64]) { let _ = out.write(cb) }\n"),
                ("maybe_uninit_write_strip", "fn bad(cb: scoped fn() -> i64, mut out: MaybeUninit[fn() -> i64]) { let _ = out.write(cb) }\n"),
                ("slice_set_escape", "fn bad(cb: scoped fn() -> i64, out: []mut scoped fn() -> i64) { out.set(0, cb) }\n"),
                ("slice_fill_escape", "fn bad(cb: scoped fn() -> i64, out: []mut scoped fn() -> i64) { out.fill(cb) }\n"),
                ("slice_copy_escape", "fn bad(src: []scoped fn() -> i64, out: []mut scoped fn() -> i64) { out.copy_from_slice(src) }\n"),
                ("field_set_escape", "struct Box { f: fn() -> i64 }\nfn bad(cb: scoped fn() -> i64, mut b: Box) { let p = field(Box.f); p.set(mut b, cb) }\n"),
                ("evacuate_escape", "import std.mem.{ArenaMgr}\nfn bad(a: ArenaMgr, cb: scoped fn() -> i64) { let _x = a.evacuate(cb) }\n"),
            ]
            for label, code in escape_cases:
                with self.subTest(escape=label):
                    p = root / f"esc_{label}.kova"
                    p.write_text(f"package esc_{label}\n{code}", encoding="utf-8")
                    codes = self.check_diag_codes(p, cwd=root, expected_rc=1)
                    self.assertIn("E0933", codes, f"{label}: expected E0933, got {codes}")

            # Mixed use of a local-bound closure (passed to verified `scoped` AND returned):
            # MUST fail `@no_alloc` (E0219), MUST heap-allocate in PIR, and MUST survive stack clobbering!
            mixed_no_alloc = root / "mixed_no_alloc.kova"
            mixed_no_alloc.write_text(
                "package mixed_na\n"
                "@no_alloc\n@no_suspend\n"
                "fn run_scoped(cb: scoped @no_alloc @no_suspend fn() -> i64) -> i64 { return cb() }\n"
                "@no_alloc\n"
                "fn bad(x: i64) -> @no_alloc @no_suspend fn() -> i64 {\n"
                "    let f = move || x + 1\n"
                "    let _ = run_scoped(f)\n"
                "    return f\n"
                "}\n",
                encoding="utf-8",
            )
            self.assertIn("E0219", self.check_diag_codes(mixed_no_alloc, cwd=root, expected_rc=1))

            mixed_run = root / "mixed_run.kova"
            mixed_run.write_text(
                "package mixed_run\n"
                "@no_suspend\n"
                "fn run_scoped(cb: scoped @no_suspend fn() -> i64) -> i64 { return cb() }\n"
                "fn make_mixed(x: i64, y: i64) -> @no_suspend fn() -> i64 {\n"
                "    let f = move || x + y\n"
                "    assert_eq(run_scoped(f), x + y)\n"
                "    return f\n"
                "}\n"
                + CLOBBER_HELPER +
                "fn main() -> i64 {\n"
                "    let f = make_mixed(100, 23)\n"
                "    let junk = clobber_stack(8, 12345)\n"
                "    assert(junk != 0)\n"
                "    assert_eq(f(), 123)\n"
                "    println(\"Q4 MIXED PASS\")\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            res = self.run_kova("run", mixed_run, cwd=root, expected_rc=0)
            self.assertIn("Q4 MIXED PASS", res.stdout)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0], *[a for a in sys.argv[1:] if a.startswith("-")]], verbosity=2)
