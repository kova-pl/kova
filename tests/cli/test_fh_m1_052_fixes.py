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

            # 3) Generic layout witness derive accepts valid concrete specialization
            #    and rejects invalid concrete specialization.
            gen_ok = root / "gen_lw_ok.kova"
            gen_ok.write_text(
                """package main
import std.mem.{NoPadding, AnyBitPattern}
@packed
@derive(NoPadding)
struct Wrap[T] { x: T }
@repr(.c)
@derive(AnyBitPattern)
struct Bits[T] { x: T }
fn need_np[T: NoPadding](v: T) { let _ = v }
fn need_abp[T: AnyBitPattern](v: T) { let _ = v }
fn main() {
    need_np(Wrap[u32] { x: 1u32 })
    need_abp(Bits[u32] { x: 2u32 })
}
""",
                encoding="utf-8",
            )
            r_ok = self._run_kova(["check", str(gen_ok)], root)
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)

            gen_bad = root / "gen_lw_bad.kova"
            gen_bad.write_text(
                """package main
import std.mem.{AnyBitPattern}
@repr(.c)
@derive(AnyBitPattern)
struct Bits[T] { x: T }
fn need_abp[T: AnyBitPattern](v: T) { let _ = v }
fn main() {
    need_abp(Bits[bool] { x: true })
}
""",
                encoding="utf-8",
            )
            r_bad = self._run_kova(["check", str(gen_bad)], root)
            self.assertNotEqual(r_bad.returncode, 0, r_bad.stdout + r_bad.stderr)
            self.assertIn("error[E0210]", r_bad.stdout + r_bad.stderr)

            # 4) Imported generic layout derive rejects invalid concrete specialization (R2-3).
            prov_dir = root / "lwprov"
            prov_dir.mkdir()
            (prov_dir / "lib.kova").write_text(
                """package lwprov
@repr(.c)
@derive(AnyBitPattern)
pub struct ImpBits[T] { pub x: T }
""",
                encoding="utf-8",
            )
            imp_bad = root / "imp_lw_bad.kova"
            imp_bad.write_text(
                """package main
import lwprov.{ImpBits}
import std.mem.{AnyBitPattern}
fn need_abp[T: AnyBitPattern](v: T) { let _ = v }
fn main() { need_abp(ImpBits[bool] { x: true }) }
""",
                encoding="utf-8",
            )
            r_imp = self._run_kova(["check", str(imp_bad)], root)
            self.assertNotEqual(r_imp.returncode, 0, r_imp.stdout + r_imp.stderr)
            self.assertIn("error[E0210]", r_imp.stdout + r_imp.stderr)

            # 5) Unconstrained generic forwarding cannot bypass layout witness bound (R2-4).
            fwd_bad = root / "fwd_lw_bad.kova"
            fwd_bad.write_text(
                """package main
import std.mem.{AnyBitPattern}
@repr(.c)
@derive(AnyBitPattern)
struct Bits[T] { x: T }
fn need_abp[T: AnyBitPattern](v: T) { let _ = v }
fn fwd[T](v: Bits[T]) { need_abp(v) }
fn main() { fwd[bool](Bits[bool] { x: true }) }
""",
                encoding="utf-8",
            )
            r_fwd = self._run_kova(["check", str(fwd_bad)], root)
            self.assertNotEqual(r_fwd.returncode, 0, r_fwd.stdout + r_fwd.stderr)
            self.assertIn("error[E0210]", r_fwd.stdout + r_fwd.stderr)

            # 6) Explicitly aligned generic NoPadding wrappers cannot forward (R3-2).
            aligned_fwd_bad = root / "aligned_np_fwd_bad.kova"
            aligned_fwd_bad.write_text(
                """package main
import std.mem.{NoPadding}
@repr(.c)
@align(8)
@derive(NoPadding)
struct Aligned[T] { x: T }
fn need_np[T: NoPadding](v: T) { let _ = v }
fn fwd[T: NoPadding](v: Aligned[T]) { need_np(v) }
fn main() { fwd[u8](Aligned[u8] { x: 1u8 }) }
""",
                encoding="utf-8",
            )
            r_afwd = self._run_kova(["check", str(aligned_fwd_bad)], root)
            self.assertNotEqual(r_afwd.returncode, 0, r_afwd.stdout + r_afwd.stderr)
            self.assertIn("error[E0210]", r_afwd.stdout + r_afwd.stderr)

            faligned_fwd_bad = root / "faligned_np_fwd_bad.kova"
            faligned_fwd_bad.write_text(
                """package main
import std.mem.{NoPadding}
@repr(.c)
@derive(NoPadding)
struct FieldAligned[T] { @align(8) x: T }
fn need_np[T: NoPadding](v: T) { let _ = v }
fn fwd[T: NoPadding](v: FieldAligned[T]) { need_np(v) }
fn main() { fwd[u8](FieldAligned[u8] { x: 1u8 }) }
""",
                encoding="utf-8",
            )
            r_fafwd = self._run_kova(["check", str(faligned_fwd_bad)], root)
            self.assertNotEqual(r_fafwd.returncode, 0, r_fafwd.stdout + r_fafwd.stderr)
            self.assertIn("error[E0210]", r_fafwd.stdout + r_fafwd.stderr)

            aligned_ok = root / "aligned_np_ok.kova"
            aligned_ok.write_text(
                """package main
import std.mem.{NoPadding}
@repr(.c)
@align(8)
@derive(NoPadding)
struct Aligned[T] { x: T }
fn need_np[T: NoPadding](v: T) { let _ = v }
fn main() { need_np(Aligned[u64] { x: 1u64 }) }
""",
                encoding="utf-8",
            )
            r_aok = self._run_kova(["check", str(aligned_ok)], root)
            self.assertEqual(r_aok.returncode, 0, r_aok.stdout + r_aok.stderr)

            # 7) Generic impl whose supertrait requires a layout witness uses impl_id bounds (R3-3).
            impl_super_ok = root / "impl_lw_super_ok.kova"
            impl_super_ok.write_text(
                """package main
import std.mem.{AnyBitPattern}
@repr(.c)
@derive(AnyBitPattern)
struct Bits[T] { x: T }
trait Wire: AnyBitPattern {
    fn tag(self) -> i64
}
impl[T: AnyBitPattern] Wire for Bits[T] {
    fn tag(self) -> i64 { return 1 }
}
fn main() {
    let b = Bits[u32] { x: 7u32 }
    assert_eq(b.tag(), 1)
}
""",
                encoding="utf-8",
            )
            r_isup = self._run_kova(["check", str(impl_super_ok)], root)
            self.assertEqual(r_isup.returncode, 0, r_isup.stdout + r_isup.stderr)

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

@packed
struct PackedArr {
    tag: u8,
    pair: [2]u32,
}

@repr(.c)
struct PaddedInner {
    a: u32,
    b: u8,
}

@packed
struct PackedNested {
    tag: u8,
    inner: PaddedInner,
    tail: u8,
}

@repr(.c)
struct AlignedArr {
    @align(8) buf: [2]u8,
    after: u8,
}

struct GhostAgg {
    x: i64,
    y: i64,
}

struct WithGhost[T] {
    @ghost note: GhostAgg,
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

const fn make_packed_arr() -> PackedArr {
    return PackedArr { tag: 11u8, pair: [0x11223344u32, 0x55667788u32] }
}

const fn make_packed_nested() -> PackedNested {
    return PackedNested { tag: 13u8, inner: PaddedInner { a: 0x01020304u32, b: 0x7fu8 }, tail: 0x55u8 }
}

const fn make_aligned_arr() -> [2]AlignedArr {
    return [
        AlignedArr { buf: [1u8, 2u8], after: 3u8 },
        AlignedArr { buf: [4u8, 5u8], after: 6u8 },
    ]
}

const fn make_ghost() -> WithGhost[u32] {
    return WithGhost[u32] { note: GhostAgg { x: 1, y: 2 }, val: 99u32 }
}

const fn read_ghost_val(w: WithGhost[u32]) -> u32 {
    return w.val
}

const MIXED_TBL: [2]Mixed = make_mixed()
const PACKED_TBL: [2]PackedRec = make_packed()
const PACKED_ARR: PackedArr = make_packed_arr()
const PACKED_NESTED: PackedNested = make_packed_nested()
const ALIGNED_ARR: [2]AlignedArr = make_aligned_arr()
const GHOST_ITEM: WithGhost[u32] = make_ghost()
const GHOST_VAL: u32 = read_ghost_val(GHOST_ITEM)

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
    assert_eq(PACKED_ARR.tag, 11u8)
    assert_eq(PACKED_ARR.pair[0], 0x11223344u32)
    assert_eq(PACKED_ARR.pair[1], 0x55667788u32)
    assert_eq(PACKED_NESTED.tag, 13u8)
    assert_eq(PACKED_NESTED.inner.a, 0x01020304u32)
    assert_eq(PACKED_NESTED.inner.b, 0x7fu8)
    assert_eq(PACKED_NESTED.tail, 0x55u8)
    assert_eq(ALIGNED_ARR[0].buf[0], 1u8)
    assert_eq(ALIGNED_ARR[0].buf[1], 2u8)
    assert_eq(ALIGNED_ARR[0].after, 3u8)
    assert_eq(ALIGNED_ARR[1].buf[0], 4u8)
    assert_eq(ALIGNED_ARR[1].buf[1], 5u8)
    assert_eq(ALIGNED_ARR[1].after, 6u8)
    assert_eq(GHOST_ITEM.val, 99u32)
    assert_eq(GHOST_VAL, 99u32)
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["run", str(src)], root)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_m1_bug3_projected_write_preserves_live_loan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fh_m1_bug3_") as td:
            root = Path(td)
            src = root / "proj_loan.kova"
            src.write_text(
                """package main
import std.collections.vec.{Vec}
struct Flag { ok: bool }
struct Holder { view: []i64, flag: Flag }
fn main() {
    let mut xs = Vec[i64].new()
    xs.push(1)
    let mut h = Holder { view: xs.as_slice(), flag: Flag { ok: false } }
    xs.push(2)
    h.flag = Flag { ok: true }
    assert_eq(h.view[0], 1)
}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("cannot move or modify an owner while its slice is borrowed", res.stdout + res.stderr)

            # R3-1: sibling field assignment before suspension must NOT hide E0912
            # on a live non-Send closure held in the aggregate.
            susp = root / "proj_suspend_closure.kova"
            susp.write_text(
                """package main
extern "C" fn keel_coro_yield()
struct Flag { ok: bool }
struct CbHolder { cb: mut fn() -> void, flag: Flag }
fn main() {
    let mut count: i64 = 0
    let mut h = CbHolder { cb: mut || { count += 1 }, flag: Flag { ok: false } }
    h.flag = Flag { ok: true }
    unsafe { keel_coro_yield() }
    h.cb()
}
""",
                encoding="utf-8",
            )
            r_susp = self._run_kova(["check", str(susp)], root)
            self.assertNotEqual(r_susp.returncode, 0, r_susp.stdout + r_susp.stderr)
            self.assertIn("error[E0912]", r_susp.stdout + r_susp.stderr)

    def test_m1_bug4_slice_send_sync_deep_wrapper_chain(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fh_m1_bug4_") as td:
            root = Path(td)
            decls = "\n".join(f"struct W{i}[T] {{ next: W{i + 1}[T] }}" for i in range(36))
            src = root / "deep_send.kova"
            src.write_text(
                f"""package main
{decls}
struct W36[T] {{ view: []T }}
struct Boxed {{ w: W0[send once fn() -> void] }}
fn require_send[T: Send](v: T) {{ let _ = v }}
fn bad(b: Boxed) {{ require_send(b) }}
fn main() {{}}
""",
                encoding="utf-8",
            )
            res = self._run_kova(["check", str(src)], root)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            out = res.stdout + res.stderr
            self.assertTrue("error[E0905]" in out or "error[E0210]" in out, out)

            slice_ok = root / "mut_slice_send_ok.kova"
            slice_ok.write_text(
                """package main
fn require_send[T: Send](v: T) { let _ = v }
fn ok(s: []mut send once fn() -> void) { require_send(s) }
fn main() {}
""",
                encoding="utf-8",
            )
            r_ok = self._run_kova(["check", str(slice_ok)], root)
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)

            slice_sync = root / "mut_slice_sync_ok.kova"
            slice_sync.write_text(
                """package main
fn require_sync[T: Sync](v: T) { let _ = v }
fn ok(s: []mut i64) { require_sync(s) }
fn main() {}
""",
                encoding="utf-8",
            )
            r_sy = self._run_kova(["check", str(slice_sync)], root)
            self.assertEqual(r_sy.returncode, 0, r_sy.stdout + r_sy.stderr)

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
