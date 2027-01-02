#!/usr/bin/env python3
"""Regression tests for 0.5.2 Tier-S Frontend/HIR audit fixes (F-S1, F-S2, F-S3, F-S5, F-S6, F-S8)."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
KOVA_BIN = os.environ.get("KOVA_BIN", str(REPO_ROOT / "build" / "kova"))
TIMEOUT_SEC = 30


def run_kova(*args: str, cwd: Path | None = None, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("KEEL_SOURCE_ROOT", str(REPO_ROOT))
    env.setdefault("KOVA_STD_DIR", str(REPO_ROOT / "std"))
    env.setdefault("KEEL_STD_DIR", str(REPO_ROOT / "std"))
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [KOVA_BIN, *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=True,
        timeout=TIMEOUT_SEC,
    )


def combined(res: subprocess.CompletedProcess[str]) -> str:
    return (res.stdout or "") + "\n" + (res.stderr or "")


class TestAuditFeHir(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kova_audit_fe_hir_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ── F-S1: supertrait parents & cross-pkg generic method body fingerprint ──
    def test_fs1_supertrait_parent_change_invalidates_consumer(self) -> None:
        prov = self.tmp / "prov"
        cons = self.tmp / "cons"
        prov.mkdir()
        cons.mkdir()
        (prov / "mod.kova").write_text('Mod { name: "fs1prov", version: "0.1.0" }\n', encoding="utf-8")
        (prov / "lib.kova").write_text(
            "package fs1prov\n"
            "pub trait Base {\n"
            "    fn base_val(self) -> i64\n"
            "}\n"
            "pub trait Child {\n"
            "    fn child_val(self) -> i64\n"
            "}\n",
            encoding="utf-8",
        )
        (cons / "mod.kova").write_text(
            'Mod { name: "fs1cons", version: "0.1.0", deps: { fs1prov: { path: "../prov" } } }\n',
            encoding="utf-8",
        )
        (cons / "main.kova").write_text(
            "import fs1prov\n"
            "struct Item { x: i64 }\n"
            "impl fs1prov.Child for Item {\n"
            "    fn child_val(self) -> i64 { return self.x }\n"
            "}\n"
            "pub fn main() -> i64 {\n"
            "    let it = Item { x: 7 }\n"
            "    return it.child_val()\n"
            "}\n",
            encoding="utf-8",
        )
        r1 = run_kova("check", "main.kova", cwd=cons)
        self.assertEqual(r1.returncode, 0, combined(r1))

        # Add supertrait parent `Base` to `Child` without changing method signatures.
        (prov / "lib.kova").write_text(
            "package fs1prov\n"
            "pub trait Base {\n"
            "    fn base_val(self) -> i64\n"
            "}\n"
            "pub trait Child: Base {\n"
            "    fn child_val(self) -> i64\n"
            "}\n",
            encoding="utf-8",
        )
        r2 = run_kova("check", "main.kova", cwd=cons)
        out2 = combined(r2)
        self.assertNotEqual(r2.returncode, 0, "expected supertrait change to invalidate consumer:\n" + out2)
        self.assertIn("Base", out2, "expected missing supertrait `Base` diagnostic:\n" + out2)

    def test_fs1_generic_method_body_change_invalidates_consumer(self) -> None:
        prov = self.tmp / "prov_gm"
        cons = self.tmp / "cons_gm"
        prov.mkdir()
        cons.mkdir()
        (prov / "mod.kova").write_text('Mod { name: "fs1gm", version: "0.1.0" }\n', encoding="utf-8")
        (prov / "lib.kova").write_text(
            "package fs1gm\n"
            "pub struct Wrap[T] { pub val: T }\n"
            "impl[T] Wrap[T] {\n"
            "    pub fn tag(self) -> i64 { return 11 }\n"
            "}\n"
            "pub fn make_wrap[T](v: T) -> Wrap[T] { return Wrap[T] { val: v } }\n",
            encoding="utf-8",
        )
        (cons / "mod.kova").write_text(
            'Mod { name: "fs1gmcons", version: "0.1.0", deps: { fs1gm: { path: "../prov_gm" } } }\n',
            encoding="utf-8",
        )
        (cons / "main.kova").write_text(
            "import fs1gm\n"
            "pub fn main() -> i64 {\n"
            "    let w = fs1gm.make_wrap[i64](1)\n"
            "    return w.tag()\n"
            "}\n",
            encoding="utf-8",
        )
        out_bin = self.tmp / "fs1gm_bin"
        r1 = run_kova("build", "main.kova", "-o", str(out_bin), cwd=cons)
        self.assertEqual(r1.returncode, 0, combined(r1))
        run1 = subprocess.run([str(out_bin)], timeout=TIMEOUT_SEC)
        self.assertEqual(run1.returncode, 11)

        # Edit ONLY the method body in provider.
        (prov / "lib.kova").write_text(
            "package fs1gm\n"
            "pub struct Wrap[T] { pub val: T }\n"
            "impl[T] Wrap[T] {\n"
            "    pub fn tag(self) -> i64 { return 42 }\n"
            "}\n"
            "pub fn make_wrap[T](v: T) -> Wrap[T] { return Wrap[T] { val: v } }\n",
            encoding="utf-8",
        )
        r2 = run_kova("build", "main.kova", "-o", str(out_bin), cwd=cons)
        self.assertEqual(r2.returncode, 0, combined(r2))
        run2 = subprocess.run([str(out_bin)], timeout=TIMEOUT_SEC)
        self.assertEqual(run2.returncode, 42, "stale generic method body reused after provider edit")

    def test_fs1_inline_method_array_tuple_literal_change_invalidates_consumer(self) -> None:
        prov = self.tmp / "prov_inl"
        cons = self.tmp / "cons_inl"
        prov.mkdir()
        cons.mkdir()
        (prov / "mod.kova").write_text('Mod { name: "fs1inl", version: "0.1.0" }\n', encoding="utf-8")
        (prov / "lib.kova").write_text(
            "package fs1inl\n"
            "pub struct PairWrap { pub dummy: i64 }\n"
            "impl PairWrap {\n"
            "    @inline(always)\n"
            "    pub fn tup(self) -> (i64, i64) { return (11, 22) }\n"
            "    @inline(always)\n"
            "    pub fn arr(self) -> [i64; 2] { return [3, 4] }\n"
            "}\n"
            "pub fn make_pw() -> PairWrap { return PairWrap { dummy: 0 } }\n",
            encoding="utf-8",
        )
        (cons / "mod.kova").write_text(
            'Mod { name: "fs1inlcons", version: "0.1.0", deps: { fs1inl: { path: "../prov_inl" } } }\n',
            encoding="utf-8",
        )
        (cons / "main.kova").write_text(
            "import fs1inl\n"
            "pub fn main() -> i64 {\n"
            "    let p = fs1inl.make_pw()\n"
            "    let t = p.tup()\n"
            "    let a = p.arr()\n"
            "    return t.0 + a[1]\n"
            "}\n",
            encoding="utf-8",
        )
        out_bin = self.tmp / "fs1inl_bin"
        r1 = run_kova("build", "main.kova", "-o", str(out_bin), cwd=cons)
        self.assertEqual(r1.returncode, 0, combined(r1))
        run1 = subprocess.run([str(out_bin)], timeout=TIMEOUT_SEC)
        self.assertEqual(run1.returncode, 15)

        # Edit ONLY literal elements inside the array and tuple returns.
        (prov / "lib.kova").write_text(
            "package fs1inl\n"
            "pub struct PairWrap { pub dummy: i64 }\n"
            "impl PairWrap {\n"
            "    @inline(always)\n"
            "    pub fn tup(self) -> (i64, i64) { return (40, 22) }\n"
            "    @inline(always)\n"
            "    pub fn arr(self) -> [i64; 2] { return [3, 9] }\n"
            "}\n"
            "pub fn make_pw() -> PairWrap { return PairWrap { dummy: 0 } }\n",
            encoding="utf-8",
        )
        r2 = run_kova("build", "main.kova", "-o", str(out_bin), cwd=cons)
        self.assertEqual(r2.returncode, 0, combined(r2))
        run2 = subprocess.run([str(out_bin)], timeout=TIMEOUT_SEC)
        self.assertEqual(run2.returncode, 49, "stale @inline(always) array/tuple method reused after literal edit")

    # ── F-S2: `?` implicit From conversion respects effect contracts ──
    def test_fs2_try_implicit_from_checks_effects(self) -> None:
        src = self.tmp / "fs2_effects.kova"
        src.write_text(
            "struct ErrA {}\n"
            "struct ErrIo {}\n"
            "struct ErrPanic {}\n"
            "struct ErrOk {}\n"
            "impl From[ErrA] for ErrIo {\n"
            "    fn from(e: ErrA) -> ErrIo {\n"
            "        let _ = e\n"
            '        println("io")\n'
            "        return ErrIo {}\n"
            "    }\n"
            "}\n"
            "impl From[ErrA] for ErrPanic {\n"
            "    fn from(e: ErrA) -> ErrPanic {\n"
            "        let _ = e\n"
            '        builtin.panic("boom")\n'
            "        return ErrPanic {}\n"
            "    }\n"
            "}\n"
            "impl From[ErrA] for ErrOk {\n"
            "    fn from(e: ErrA) -> ErrOk {\n"
            "        let _ = e\n"
            "        return ErrOk {}\n"
            "    }\n"
            "}\n"
            "fn fallible() -> Result[i64, ErrA] { return Err(ErrA {}) }\n"
            "@no_io fn bad_io() -> Result[i64, ErrIo] { let x = fallible()?; return Ok(x) }\n"
            "@pure fn bad_pure() -> Result[i64, ErrIo] { let x = fallible()?; return Ok(x) }\n"
            "@no_panic fn bad_panic() -> Result[i64, ErrPanic] { let x = fallible()?; return Ok(x) }\n"
            "@no_io @pure @no_panic fn good_conv() -> Result[i64, ErrOk] { let x = fallible()?; return Ok(x) }\n"
            "pub fn main() -> void { let _ = good_conv() }\n",
            encoding="utf-8",
        )
        r = run_kova("check", str(src))
        out = combined(r)
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("E0238", out, "expected @no_io E0238 on implicit `?` From conversion:\n" + out)
        self.assertIn("E0209", out, "expected @pure E0209 on implicit `?` From conversion:\n" + out)
        self.assertIn("E0239", out, "expected @no_panic E0239 on implicit `?` From conversion:\n" + out)

    def test_fs2_try_implicit_from_clean_passes(self) -> None:
        src = self.tmp / "fs2_ok.kova"
        src.write_text(
            "struct ErrA {}\n"
            "struct ErrOk {}\n"
            "impl From[ErrA] for ErrOk {\n"
            "    fn from(e: ErrA) -> ErrOk { let _ = e; return ErrOk {} }\n"
            "}\n"
            "fn fallible() -> Result[i64, ErrA] { return Err(ErrA {}) }\n"
            "@no_io @pure @no_panic @no_alloc fn good() -> Result[i64, ErrOk] {\n"
            "    let x = fallible()?\n"
            "    return Ok(x)\n"
            "}\n"
            "pub fn main() -> void { let _ = good() }\n",
            encoding="utf-8",
        )
        r = run_kova("check", str(src))
        self.assertEqual(r.returncode, 0, combined(r))

    # ── F-S3: borrow checker depth > 4 must NOT fail open ──
    def test_fs3_deep_mut_slice_still_checked_and_recursive_terminates(self) -> None:
        # 5 nested Option wrappers around mut []i64 (previously depth > 4 returned false).
        src_bad = self.tmp / "fs3_deep_escape.kova"
        src_bad.write_text(
            "struct W1 { v: mut []i64 }\n"
            "struct W2 { v: W1 }\n"
            "struct W3 { v: W2 }\n"
            "struct W4 { v: W3 }\n"
            "struct W5 { v: W4 }\n"
            "fn escape_deep() -> W5 {\n"
            "    let mut buf: [i64; 2] = [1, 2]\n"
            "    return W5 { v: W4 { v: W3 { v: W2 { v: W1 { v: buf.as_mut_slice() } } } } }\n"
            "}\n"
            "pub fn main() -> void { let _ = escape_deep() }\n",
            encoding="utf-8",
        )
        r_bad = run_kova("check", str(src_bad))
        self.assertNotEqual(r_bad.returncode, 0, "depth-5 escaping mut slice must be rejected:\n" + combined(r_bad))

        # Recursive struct with no borrows must terminate cleanly without false positive.
        src_rec = self.tmp / "fs3_recursive_ok.kova"
        src_rec.write_text(
            "struct Node { val: i64, next: Option[*Node] }\n"
            "pub fn make_node(v: i64) -> Node { return Node { val: v, next: None } }\n"
            "pub fn main() -> i64 { return make_node(0).val }\n",
            encoding="utf-8",
        )
        r_rec = run_kova("check", str(src_rec))
        self.assertEqual(r_rec.returncode, 0, combined(r_rec))

    def test_fs3_deep_inline_array_borrow_escape_fails_closed(self) -> None:
        # Exceed BORROW_TYPE_WALK_MAX_DEPTH (64) with nested structs wrapping
        # both a borrow view and an inline array. Returning a borrow of the
        # parameter's inline array must be rejected (BQ_ARRAY fails closed).
        depth = 68
        lines = ["struct L0 { view: []i64, arr: [i64; 2] }"]
        for i in range(1, depth + 1):
            lines.append(f"struct L{i} {{ v: L{i - 1} }}")
        chain = ".v" * depth
        lines.append(f"fn escape_arr(x: L{depth}) -> []i64 {{ return x{chain}.arr.as_slice() }}")
        lines.append("pub fn main() -> void {}")
        src = self.tmp / "fs3_deep_array_escape.kova"
        src.write_text("\n".join(lines) + "\n", encoding="utf-8")
        r = run_kova("check", str(src))
        out = combined(r)
        self.assertNotEqual(r.returncode, 0, "depth-68 inline array borrow escape must fail closed:\n" + out)
        self.assertIn("error[E", out, out)

    # ── F-S5: spoofed package names cannot bypass @no_suspend ──
    def test_fs5_spoofed_rt_pkg_cannot_bypass_no_suspend(self) -> None:
        for pkg in ("rt.spoof", "runtime.spoof", "stage1.spoof"):
            with self.subTest(pkg=pkg):
                src = self.tmp / f"{pkg.replace('.', '_')}.kova"
                src.write_text(
                    f"package {pkg}\n"
                    'extern "C" fn keel_coro_yield()\n'
                    "fn helper() -> void { unsafe { keel_coro_yield() } }\n"
                    "@no_suspend fn bad() -> void { helper() }\n"
                    "pub fn main() -> void { bad() }\n",
                    encoding="utf-8",
                )
                r = run_kova("check", str(src))
                out = combined(r)
                self.assertNotEqual(r.returncode, 0, f"spoofed package `{pkg}` bypassed @no_suspend:\n{out}")
                self.assertTrue("E0971" in out or "E0914" in out, out)

    # ── F-S6: callback index >= 64 emits explicit E0972 ──
    def test_fs6_effects_of_param_ge_64_rejected(self) -> None:
        params = ", ".join([f"p{i}: i64" for i in range(64)] + ["cb: fn() -> void"])
        src = self.tmp / "fs6_cb64.kova"
        src.write_text(
            f"@effects_of(cb) fn too_many({params}) -> void {{ cb() }}\n"
            "pub fn main() -> void {}\n",
            encoding="utf-8",
        )
        r = run_kova("check", str(src))
        out = combined(r)
        self.assertNotEqual(r.returncode, 0, "expected E0972 for @effects_of param index 64:\n" + out)
        self.assertIn("E0972", out, out)

    # ── F-S8: reconciled diagnostic registry entries ──
    def test_fs8_registry_codes_reconciled(self) -> None:
        expected = {
            "E0972": "effects_of_param",
            "E0981": "unsafe_mem_or_tls_escape",
            "E0982": "unsafe_ffi_policy",
            "E0989": "dma_pin",
            "E0990": "external_release",
            "E0991": "no_suspend_trait_impl",
        }
        for code, slug in expected.items():
            with self.subTest(code=code):
                r = run_kova("explain", "--diagnostic", code)
                self.assertEqual(r.returncode, 0, combined(r))
                card = json.loads(r.stdout)
                self.assertEqual(card.get("schema"), "kova.diag-explain.v1", card)
                self.assertEqual(card.get("code"), code, card)
                self.assertEqual(card.get("slug"), slug, card)
                self.assertTrue(card.get("invariant") and card.get("wrong") and card.get("right"), card)

    # ── F1–F4 iterative DFS type-walker regressions ──
    def test_f1_depth_revisit_suspend_sig_builds_and_runs(self) -> None:
        # Leaf is first reached at depth 5 (so Mid.cb sits at depth 7 > 6),
        # then revisited at depth 1 (so Mid.cb sits at depth 3 <= 6).
        lib = self.tmp / "f1lib"
        app = self.tmp / "f1app"
        lib.mkdir()
        app.mkdir()
        (lib / "mod.kova").write_text('Mod { name: "f1lib", version: "0.1.0" }\n', encoding="utf-8")
        (lib / "lib.kova").write_text(
            "package f1lib\n"
            "pub struct Mid { pub cb: fn(i64) -> i64 }\n"
            "pub struct Leaf { pub m: Mid }\n"
            "pub struct D4 { pub v: Leaf }\n"
            "pub struct D3 { pub v: D4 }\n"
            "pub struct D2 { pub v: D3 }\n"
            "pub struct D1 { pub v: D2 }\n"
            "pub struct Root { pub deep: D1, pub shallow: Leaf }\n"
            "pub fn invoke(r: Root, x: i64) -> i64 {\n"
            "    return (r.shallow.m.cb)(x)\n"
            "}\n",
            encoding="utf-8",
        )
        (app / "mod.kova").write_text(
            'Mod { name: "f1app", version: "0.1.0", deps: { f1lib: { path: "../f1lib" } } }\n',
            encoding="utf-8",
        )
        (app / "main.kova").write_text(
            "import f1lib\n"
            "fn add_ten(x: i64) -> i64 { return x + 10 }\n"
            "pub fn main() -> i64 {\n"
            "    let m = f1lib.Mid { cb: add_ten }\n"
            "    let leaf = f1lib.Leaf { m: m }\n"
            "    let d = f1lib.D1 { v: f1lib.D2 { v: f1lib.D3 { v: f1lib.D4 { v: leaf } } } }\n"
            "    let r = f1lib.Root { deep: d, shallow: leaf }\n"
            "    return f1lib.invoke(r, 32)\n"
            "}\n",
            encoding="utf-8",
        )
        out_bin = self.tmp / "f1_bin"
        r = run_kova("build", "main.kova", "-o", str(out_bin), cwd=app)
        self.assertEqual(r.returncode, 0, combined(r))
        run_res = subprocess.run([str(out_bin)], timeout=TIMEOUT_SEC)
        self.assertEqual(run_res.returncode, 42)

    def test_f2_duplicate_non_borrow_at_depth_gt_64_passes(self) -> None:
        # `u8` is seen first at depth 1 (`L64.first`), then revisited at depth 65 (`L0.a`).
        # Duplicate check must run BEFORE the depth > 64 fail-closed check.
        lines = ["struct L0 { a: u8 }"]
        for i in range(1, 64):
            lines.append(f"struct L{i} {{ v: L{i - 1} }}")
        lines.append("struct L64 { first: u8, v: L63 }")
        val = "L0 { a: 7 }"
        for i in range(1, 64):
            val = f"L{i} {{ v: {val} }}"
        val = f"L64 {{ first: 1, v: {val} }}"
        lines.append("fn make_deep() -> L64 {")
        lines.append("    let mut buf: [u8; 2] = [1, 2]")
        lines.append("    let _ = buf.as_mut_slice()")
        lines.append(f"    return {val}")
        lines.append("}")
        lines.append("pub fn main() -> void { let _ = make_deep() }")
        src = self.tmp / "f2_dup_depth65.kova"
        src.write_text("\n".join(lines) + "\n", encoding="utf-8")
        r = run_kova("check", str(src))
        self.assertEqual(r.returncode, 0, combined(r))

    def test_f3_f4_wide_struct_1025_fields_passes(self) -> None:
        # A 1,025-field struct of `u8` uses only 2 DFS cursor frames and 2 visited entries;
        # it must not overflow any fixed pending-child worklist or fail closed as borrowing.
        n = 1025
        fields = ", ".join(f"f{i}: u8" for i in range(n))
        inits = ", ".join(f"f{i}: 0" for i in range(n))
        src = self.tmp / "f3_f4_wide_1025.kova"
        src.write_text(
            f"struct Wide {{ {fields} }}\n"
            "fn make_wide() -> Wide {\n"
            "    let mut buf: [u8; 2] = [1, 2]\n"
            "    let _ = buf.as_mut_slice()\n"
            f"    return Wide {{ {inits} }}\n"
            "}\n"
            "pub fn main() -> void { let _ = make_wide() }\n",
            encoding="utf-8",
        )
        r = run_kova("check", str(src))
        self.assertEqual(r.returncode, 0, combined(r))


if __name__ == "__main__":
    unittest.main(verbosity=2)
