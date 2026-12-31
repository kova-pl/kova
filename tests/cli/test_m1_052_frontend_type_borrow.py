"""Regression tests for 0.5.2 Frontend/Type/Borrow hardening (M1-BUG-1..M1-BUG-6)."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def compiler_bin() -> Path:
    return Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class M1FrontendTypeBorrowTests(unittest.TestCase):
    def run_cmd(self, subcmd: str, source: str, name: str = "case.kova"):
        with tempfile.TemporaryDirectory(prefix="m1-fh-test-") as tmp:
            src = Path(tmp) / name
            src.write_text(source, encoding="utf-8")
            env = dict(os.environ)
            env["KOVA_NO_CACHE"] = "1"
            return subprocess.run(
                [str(compiler_bin()), subcmd, str(src)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )

    def run_check(self, source: str, name: str = "case.kova"):
        return self.run_cmd("check", source, name)

    def run_exec(self, source: str, name: str = "case.kova"):
        return self.run_cmd("run", source, name)

    # ── M1-BUG-1: Layout witness structural validation & imported bypass ──

    def test_m1_bug1_imported_nominal_without_witness_rejected(self):
        res = self.run_check(
            """\
import std.mem.{BitwiseCopy, AnyBitPattern, NoPadding, Block}

fn require_bc[T: BitwiseCopy](x: T) {}

fn test_imported(b: Block[u32]) {
    require_bc(b)
}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("BitwiseCopy", res.stdout + res.stderr)

    def test_m1_bug1_local_derive_layout_witnesses_validated_e0946(self):
        cases = [
            (
                "@derive(AnyBitPattern)\nstruct NoRepr { x: u32 }\nfn main() {}\n",
                "add `@repr(.c)`",
            ),
            (
                "@repr(.c)\n@derive(AnyBitPattern)\nstruct HasBool { b: bool }\nfn main() {}\n",
                "field of type `bool`",
            ),
            (
                "@repr(.c)\n@derive(NoPadding)\nstruct Padded { a: u8, b: u32 }\nfn main() {}\n",
                "contains padding",
            ),
            (
                "@unique\nstruct Res { fd: i64 }\n@derive(BitwiseCopy)\nstruct Wrap { r: Res }\nfn main() {}\n",
                "cannot derive BitwiseCopy",
            ),
        ]
        for source, expected in cases:
            with self.subTest(expected=expected):
                res = self.run_check(source)
                out = res.stdout + res.stderr
                self.assertNotEqual(res.returncode, 0, out)
                self.assertIn("E0946", out)
                self.assertIn(expected, out)

    # ── M1-BUG-2: CtFrame .rodata struct ABI layout & generic ct_member ──

    def test_m1_bug2_const_rodata_struct_abi_layout(self):
        res = self.run_exec(
            """\
struct Reordered {
    tag: u8,
    big: i64,
    flag: u8,
}

@packed
struct PackedWire {
    tag: u8,
    val: u32,
}

struct WithGhost {
    @ghost marker: i64,
    a: u8,
    b: i64,
}

struct GenericBox[T] {
    tag: u8,
    value: T,
}

const R: Reordered = Reordered { tag: 7, big: 123456789, flag: 9 }
const P: PackedWire = PackedWire { tag: 3, val: 42 }
const G: WithGhost = WithGhost { marker: 0, a: 5, b: 99 }
const B: GenericBox[i64] = GenericBox[i64] { tag: 1, value: 777 }

fn main() -> i64 {
    assert_eq(R.tag, 7)
    assert_eq(R.big, 123456789)
    assert_eq(R.flag, 9)
    assert_eq(P.tag, 3)
    assert_eq(P.val, 42)
    assert_eq(G.a, 5)
    assert_eq(G.b, 99)
    assert_eq(B.tag, 1)
    assert_eq(B.value, 777)
    return 0
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    # ── M1-BUG-3: Closure loan propagation & non-aborting check_live_loans ──

    def test_m1_bug3_callable_in_struct_tracks_capture_loan(self):
        res = self.run_check(
            """\
struct Holder {
    f: fn() -> i64,
}

fn bad() -> i64 {
    let mut x: i64 = 10
    let h = Holder { f: || x }
    x = 20
    return (h.f)()
}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)

    # ── M1-BUG-4: []T: Send requires T: Sync; []mut T: Sync <=> T: Sync ──

    def test_m1_bug4_slice_send_requires_sync_and_mut_slice_preserves_sync(self):
        res_bad = self.run_check(
            """\
import std.sync.{Cell}

fn need_send[T: Send](x: T) {}

fn reject_imm_slice_send(s: []Cell[i64]) {
    need_send(s)
}
"""
        )
        self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)

        res_wrap_bad = self.run_check(
            """\
import std.sync.{Cell}

struct SliceWrap[T] {
    data: []T,
}

fn need_send[T: Send](x: T) {}

fn reject_generic_wrap_send(w: SliceWrap[Cell[i64]]) {
    need_send(w)
}
"""
        )
        self.assertNotEqual(res_wrap_bad.returncode, 0, res_wrap_bad.stdout + res_wrap_bad.stderr)

        res_mut_sync_ok = self.run_check(
            """\
fn need_sync[T: Sync](x: T) {}

fn accept_mut_slice_sync(s: []mut i64) {
    need_sync(s)
}
"""
        )
        self.assertEqual(res_mut_sync_ok.returncode, 0, res_mut_sync_ok.stdout + res_mut_sync_ok.stderr)

    # ── M1-BUG-5: Generic Field.get E0963 check & multi-hop projection ──

    def test_m1_bug5_generic_field_proj_get_unique_rejected_e0963(self):
        res = self.run_check(
            """\
@unique
struct Token { id: i64 }

struct Boxed[T] { item: T }

fn read_item[T](b: Boxed[T]) -> T {
    let f = Field[Boxed[T], T].of(.item)
    return f.get(b)
}

fn main() {
    let b = Boxed[Token] { item: Token { id: 1 } }
    let _ = read_item(b)
}
"""
        )
        out = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, out)
        self.assertIn("E0963", out)

    # ── M1-BUG-6: Distinct HirExpr flags (no DEFERRED_MUT_ARG/ARM_MOVE collision) ──

    def test_m1_bug6_arm_move_and_deferred_mut_arg_no_collision(self):
        res = self.run_exec(
            """\
@unique
struct Counter { val: i64 }

fn bump(mut c: Counter) -> i64 {
    c.val += 1
    return c.val
}

fn main() -> i64 {
    let opt: Option[Counter] = Some(Counter { val: 41 })
    let out = match opt {
        Some(move c) => {
            let mut local = move c
            bump(mut local)
        },
        None => 0,
    }
    assert_eq(out, 42)
    return 0
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
