"""Regression tests for 0.5.2 fh-m1 (Carbon M1-BUG-1..6 frontend/type/borrow fixes).

Covers:
  - M1-BUG-1: layout witness traits (`BitwiseCopy`, `AnyBitPattern`, `NoPadding`)
    skip the optimistic imported bypass and validate local `@derive(...)` with E0946.
  - M1-BUG-2: `CtFrame` `.rodata` struct layout matches ABI ordering, `@packed`,
    `@repr(.c)`, explicit field align, `@ghost` erasure, and generic substitution.
  - M1-BUG-3: `check_live_loans` continues past malformed loans without failing open
    on subsequent conflicts, `collect_capture_sources` uses `type_may_hold_callable`,
    and `commit_assign_ownership` keeps callable-store definitions consistent.
  - M1-BUG-4: `[]T: Send` requires `T: Sync` (not `T: Send`), generic wrappers with
    `&T` / `[]T` enforce `T: Sync` for `Send`, and `[]mut T: Sync <=> T: Sync`.
  - M1-BUG-5: `check_field_proj_expr` substitutes generic args onto `fd.type_id` and
    `mono_clone_expr` re-checks `HIR_FOP_GET` uniqueness after substitution.
  - M1-BUG-6: `HirExpr.flags` is widened to `u32` with disjoint bit assignments
    (eliminating `HIR_EFLAG_DEFERRED_MUT_ARG == HIR_EFLAG_ARM_MOVE`).
"""

from __future__ import annotations

import os
from pathlib import Path
import re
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
        Path("/tmp/kova-052-fresh/kova"),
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


class TestFhM1052Fixes(unittest.TestCase):
    kova_bin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.kova_bin = resolve_kova_bin()

    def _run_kova(self, args: list[str], cwd: Path, timeout: int = 30) -> subprocess.CompletedProcess[str]:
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

    def test_m1_bug1_layout_witness_validation_and_no_imported_bypass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fh_m1_bug1_") as td:
            root = Path(td)
            # 1) Imported nominal without @derive(BitwiseCopy) must NOT bypass E0210.
            ext_dir = root / "ext"
            ext_dir.mkdir()
            (ext_dir / "ext.kova").write_text(
                "package ext\npub struct Unwitnessed { pub v: i64 }\n",
                encoding="utf-8",
            )
            consumer = root / "consumer.kova"
            consumer.write_text(
                """package consumer
import ext.{Unwitnessed}
import std.mem.{BitwiseCopy}
fn req[T: BitwiseCopy](x: T) { let _ = x }
fn main() { req(Unwitnessed { v: 1 }) }
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(consumer)], root)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("error[E0210]", res.stdout + res.stderr)

            # 2) Local @derive layout witness violations emit E0946.
            bad_cases = (
                ("any_no_repr", "@derive(AnyBitPattern)\nstruct Wire { v: u32 }\nfn main() {}", "add `@repr(.c)`"),
                ("any_bool", "@repr(.c)\n@derive(AnyBitPattern)\nstruct Wire { b: bool }\nfn main() {}", "field of type `bool`"),
                ("nopad_internal", "@repr(.c)\n@derive(NoPadding)\nstruct Wire { a: u8, b: u32 }\nfn main() {}", "contains padding"),
                ("nopad_trailing", "@repr(.c)\n@derive(NoPadding)\nstruct Wire { b: u32, a: u8 }\nfn main() {}", "contains padding"),
                ("bwc_unique", "@unique\nstruct Res { h: i64 }\n@derive(BitwiseCopy)\nstruct Wrap { r: Res }\nfn main() {}", "cannot derive BitwiseCopy"),
            )
            for name, code, needle in bad_cases:
                with self.subTest(case=name):
                    src = root / f"{name}.kova"
                    src.write_text("package main\n" + code, encoding="utf-8")
                    r = self._run_kova(["check", str(src)], root)
                    self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                    out = r.stdout + r.stderr
                    self.assertIn("error[E0946]", out, out)
                    self.assertIn(needle, out, out)

    def test_m1_bug2_ctfe_rodata_struct_abi_layout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fh_m1_bug2_") as td:
            root = Path(td)
            src = root / "rodata_layout.kova"
            src.write_text(
                """package main
struct Mixed {
    a: u8,
    b: u64,
    c: u16,
}

@packed
struct PackedRec {
    tag: u8,
    word: u32,
}

struct WithGhost[T] {
    @ghost note: i64,
    val: T,
}

const fn make_mixed() -> [2]Mixed {
    return [
        Mixed { a: 7u8, b: 0x0102030405060708u64, c: 0x1234u16 },
        Mixed { a: 9u8, b: 0x1112131415161718u64, c: 0x5678u16 },
    ]
}

const fn make_packed() -> [2]PackedRec {
    return [
        PackedRec { tag: 3u8, word: 0xaabbccddu32 },
        PackedRec { tag: 5u8, word: 0x11223344u32 },
    ]
}

const fn make_ghost() -> WithGhost[u32] {
    return WithGhost[u32] { note: 42, val: 99u32 }
}

const MIXED_TBL: [2]Mixed = make_mixed()
const PACKED_TBL: [2]PackedRec = make_packed()
const GHOST_ITEM: WithGhost[u32] = make_ghost()

fn main() {
    assert_eq(MIXED_TBL[0].a, 7u8)
    assert_eq(MIXED_TBL[0].b, 0x0102030405060708u64)
    assert_eq(MIXED_TBL[0].c, 0x1234u16)
    assert_eq(MIXED_TBL[1].a, 9u8)
    assert_eq(MIXED_TBL[1].b, 0x1112131415161718u64)
    assert_eq(MIXED_TBL[1].c, 0x5678u16)
    assert_eq(PACKED_TBL[0].tag, 3u8)
    assert_eq(PACKED_TBL[0].word, 0xaabbccddu32)
    assert_eq(PACKED_TBL[1].tag, 5u8)
    assert_eq(PACKED_TBL[1].word, 0x11223344u32)
    assert_eq(GHOST_ITEM.val, 99u32)
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["run", str(src)], root)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_m1_bug3_lifetime_flow_source_invariants(self) -> None:
        lf_src = (ROOT / "compiler" / "hir_facts" / "lifetime_flow.kova").read_text(encoding="utf-8")
        self.assertIn("saw_incomplete = true", lf_src)
        self.assertIn("complete: !saw_incomplete", lf_src)
        borrow_src = (ROOT / "compiler" / "kova_hir_borrow.kova").read_text(encoding="utf-8")
        self.assertIn("} else if type_may_hold_callable(hir, cap.type_id) {", borrow_src)
        self.assertIn("let record_assign_def = has_new_owners || records_callable", borrow_src)

    def test_m1_bug4_slice_send_sync_source_and_generics(self) -> None:
        pool_src = (ROOT / "compiler" / "kova_hir_pool.kova").read_text(encoding="utf-8")
        # Verify []T Send comes from T: Sync while []mut T preserves T: Sync for Sync.
        self.assertIn("tparam_send_via_sync_masks", pool_src)
        resolve_src = (ROOT / "compiler" / "kova_hir_resolve.kova").read_text(encoding="utf-8")
        self.assertIn("if r.kind == HIR_TY_SLICE {\n        return hir_type_preserves_sync(", resolve_src)
        self.assertIn("fn hir_type_send_tparam_mask(", resolve_src)

    def test_m1_bug5_generic_field_proj_unique_get_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fh_m1_bug5_") as td:
            root = Path(td)
            bad = root / "bad_proj.kova"
            bad.write_text(
                """package main
@unique
struct Tok { id: i64 }
struct Box[T] { inner: T }
fn bad(b: Box[Tok]) -> Tok {
    let f = field(Box[Tok].inner)
    return f.get(b)
}
fn main() {}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(bad)], root)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("error[E0963]", res.stdout + res.stderr)

            bad_mono = root / "bad_proj_mono.kova"
            bad_mono.write_text(
                """package main
@unique
struct Tok { id: i64 }
struct Box[T] { inner: T }
fn take[T](b: Box[T]) -> T {
    let f = field(Box[T].inner)
    return f.get(b)
}
fn main() {
    let _ = take[Tok](Box[Tok] { inner: Tok { id: 1 } })
}
""",
                encoding="utf-8",
            )
            res_m = self._run_kova(["check", str(bad_mono)], root)
            self.assertNotEqual(res_m.returncode, 0, res_m.stdout + res_m.stderr)
            self.assertIn("error[E0963]", res_m.stdout + res_m.stderr)

    def test_m1_bug6_hir_expr_flags_disjoint_u32(self) -> None:
        model_src = (ROOT / "compiler" / "kova_hir_model.kova").read_text(encoding="utf-8")
        vals: dict[str, int] = {}
        for m in re.finditer(r"pub const (HIR_EFLAG_[A-Z0-9_]+): u32 = (\d+)", model_src):
            vals[m.group(1)] = int(m.group(2))
        self.assertIn("HIR_EFLAG_DEFERRED_MUT_ARG", vals)
        self.assertIn("HIR_EFLAG_ARM_MOVE", vals)
        self.assertIn("HIR_EFLAG_LET_FORM", vals)
        self.assertIn("HIR_EFLAG_CALL_LOCAL_UNSAFE", vals)
        nonzero = [(k, v) for k, v in vals.items() if v != 0]
        seen: dict[int, str] = {}
        for k, v in nonzero:
            self.assertEqual(v & (v - 1), 0, f"{k}={v} is not a power of 2")
            self.assertNotIn(v, seen, f"flag bit collision: {k} == {seen.get(v)} == {v}")
            seen[v] = k


if __name__ == "__main__":
    unittest.main()
