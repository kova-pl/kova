"""Regression tests for LLVM Unicode scalar validation on char casts (R35 PR-01)."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()

TRAP_MSG = "invalid unicode scalar value in char cast"

OPT_LEVELS = (0, 2)

# Runtime-driven program: reads two bytes (case_id, zero_mask) via extern "C" getchar()
# so --opt=2 cannot constant-fold away the runtime char-cast validation paths.
RUNTIME_PROGRAM = """\
extern "C" fn getchar() -> i32

fn read_u32() -> u32 {
    let raw = unsafe { getchar() }
    return raw as u32
}

fn u32_to_char(v: u32) -> char { return v as char }
fn i32_to_char(v: i32) -> char { return v as char }
fn u16_to_char(v: u16) -> char { return v as char }
fn i16_to_char(v: i16) -> char { return v as char }
fn i8_to_char(v: i8) -> char { return v as char }
fn u64_to_char(v: u64) -> char { return v as char }
fn i64_to_char(v: i64) -> char { return v as char }
fn char_identity(c: char) -> char { return c as char }
fn i32_to_u32(v: i32) -> u32 { return v as u32 }
fn u32_to_i32(v: u32) -> i32 { return v as i32 }

fn main() -> i64 {
    let case_id = read_u32()
    let z32 = read_u32()
    let zi32 = z32 as i32
    let z64 = z32 as u64
    let zi64 = z32 as i64
    let z16 = z32 as u16
    let zi16 = z32 as i16
    let zi8 = z32 as i8

    // Valid Unicode scalar boundaries (0, 0xD7FF, 0xE000, 0x10FFFF)
    if case_id == 1 {
        let c0 = u32_to_char(0 ^ z32)
        let c1 = i32_to_char(0 ^ zi32)
        let c2 = u64_to_char(0 ^ z64)
        let c3 = i64_to_char(0 ^ zi64)
        assert((c0 as u32) == 0)
        assert((c1 as u32) == 0)
        assert((c2 as u32) == 0)
        assert((c3 as u32) == 0)
        assert((char_identity(c0) as u32) == 0)
        return 0
    }
    if case_id == 2 {
        let c0 = u32_to_char(0xD7FF ^ z32)
        let c1 = i32_to_char(0xD7FF ^ zi32)
        let c2 = u64_to_char(0xD7FF ^ z64)
        let c3 = i64_to_char(0xD7FF ^ zi64)
        assert((c0 as u32) == 0xD7FF)
        assert((c1 as u32) == 0xD7FF)
        assert((c2 as u32) == 0xD7FF)
        assert((c3 as u32) == 0xD7FF)
        assert((char_identity(c0) as u32) == 0xD7FF)
        return 0
    }
    if case_id == 3 {
        let c0 = u32_to_char(0xE000 ^ z32)
        let c1 = i32_to_char(0xE000 ^ zi32)
        let c2 = u64_to_char(0xE000 ^ z64)
        let c3 = i64_to_char(0xE000 ^ zi64)
        assert((c0 as u32) == 0xE000)
        assert((c1 as u32) == 0xE000)
        assert((c2 as u32) == 0xE000)
        assert((c3 as u32) == 0xE000)
        assert((char_identity(c0) as u32) == 0xE000)
        return 0
    }
    if case_id == 4 {
        let c0 = u32_to_char(0x10FFFF ^ z32)
        let c1 = i32_to_char(0x10FFFF ^ zi32)
        let c2 = u64_to_char(0x10FFFF ^ z64)
        let c3 = i64_to_char(0x10FFFF ^ zi64)
        assert((c0 as u32) == 0x10FFFF)
        assert((c1 as u32) == 0x10FFFF)
        assert((c2 as u32) == 0x10FFFF)
        assert((c3 as u32) == 0x10FFFF)
        assert((char_identity(c0) as u32) == 0x10FFFF)
        return 0
    }

    // Same-width i32 <-> u32 casts must NOT trigger Unicode scalar validation
    if case_id == 5 {
        let a = i32_to_u32(-1 ^ zi32)
        let b = u32_to_i32(0xD800 ^ z32)
        let c = u32_to_i32(0xFFFFFFFF ^ z32)
        assert(a == 0xFFFFFFFF)
        assert(b == 0xD800)
        assert(c == -1)
        return 0
    }

    // Surrogate range traps (0xD800, 0xDFFF)
    if case_id == 10 {
        let _ = u32_to_char(0xD800 ^ z32)
        return 1
    }
    if case_id == 11 {
        let _ = i32_to_char(0xD800 ^ zi32)
        return 1
    }
    if case_id == 12 {
        let _ = u16_to_char(0xD800 ^ z16)
        return 1
    }
    if case_id == 13 {
        let _ = u32_to_char(0xDFFF ^ z32)
        return 1
    }
    if case_id == 14 {
        let _ = i32_to_char(0xDFFF ^ zi32)
        return 1
    }
    if case_id == 15 {
        let _ = u64_to_char(0xDFFF ^ z64)
        return 1
    }

    // Above 0x10FFFF traps (0x110000, 0xFFFFFFFF)
    if case_id == 20 {
        let _ = u32_to_char(0x110000 ^ z32)
        return 1
    }
    if case_id == 21 {
        let _ = i32_to_char(0x110000 ^ zi32)
        return 1
    }
    if case_id == 22 {
        let _ = u32_to_char(0xFFFFFFFF ^ z32)
        return 1
    }
    if case_id == 23 {
        let _ = u64_to_char(0xFFFFFFFF ^ z64)
        return 1
    }

    // Negative signed integer traps (-1i32, -1i64, -1i16, -1i8)
    if case_id == 30 {
        let _ = i32_to_char(-1 ^ zi32)
        return 1
    }
    if case_id == 31 {
        let _ = i64_to_char(-1 ^ zi64)
        return 1
    }
    if case_id == 32 {
        let _ = i16_to_char(-1 ^ zi16)
        return 1
    }
    if case_id == 33 {
        let _ = i8_to_char(-1 ^ zi8)
        return 1
    }

    // Wider than 32-bit integers whose low 32 bits are valid Unicode scalars
    if case_id == 40 {
        // 0x1_0000_0041 (low 32 bits == 'A')
        let _ = u64_to_char(4294967361 ^ z64)
        return 1
    }
    if case_id == 41 {
        // 0x1_0000_0000 (low 32 bits == 0)
        let _ = u64_to_char(4294967296 ^ z64)
        return 1
    }
    if case_id == 42 {
        // 0x1_0000_0041 as signed i64
        let _ = i64_to_char(4294967361 ^ zi64)
        return 1
    }

    return 99
}
"""

IR_INVARIANT_PROGRAM = """\
pub fn char_id_fast(c: char) -> char { return c as char }
pub fn i32_to_u32_fast(x: i32) -> u32 { return x as u32 }
pub fn u32_to_i32_fast(x: u32) -> i32 { return x as i32 }
pub fn u32_to_char_checked(x: u32) -> char { return x as char }
pub fn i32_to_char_checked(x: i32) -> char { return x as char }
pub fn u64_to_char_checked(x: u64) -> char { return x as char }
fn main() -> i64 { return 0 }
"""


def _extract_fn_ir(ir: str, fn_suffix: str) -> str:
    pattern = rf'(?ms)^define [^\n]*@[^\n(]*{re.escape(fn_suffix)}"?\([^\n]*\n(.*?)^\}}'
    match = re.search(pattern, ir)
    if match is None:
        raise AssertionError(f"Could not find LLVM IR function matching {fn_suffix!r}")
    return match.group(0)


class TestR35LlvmCharCast(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to compiler binary: {KOVA}")

    def _build_env(self, tmp_dir: Path) -> dict[str, str]:
        return dict(
            os.environ,
            KEEL_FRONTEND_CACHE="0",
            KEEL_CGU_CACHE="0",
            KEEL_GLOBAL_CACHE_DIR=str(tmp_dir / "cache"),
        )

    def _run_case(self, exe: Path, case_id: int) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [str(exe)],
            input=bytes([case_id, 0]),
            capture_output=True,
            timeout=15,
        )

    def test_unicode_scalar_validation_opt0_and_opt2(self) -> None:
        valid_cases = (
            (1, "0"),
            (2, "0xD7FF"),
            (3, "0xE000"),
            (4, "0x10FFFF"),
            (5, "i32<->u32 same-width"),
        )
        trap_cases = (
            (10, "u32 0xD800"),
            (11, "i32 0xD800"),
            (12, "u16 0xD800"),
            (13, "u32 0xDFFF"),
            (14, "i32 0xDFFF"),
            (15, "u64 0xDFFF"),
            (20, "u32 0x110000"),
            (21, "i32 0x110000"),
            (22, "u32 0xFFFFFFFF"),
            (23, "u64 0xFFFFFFFF"),
            (30, "i32 -1"),
            (31, "i64 -1"),
            (32, "i16 -1"),
            (33, "i8 -1"),
            (40, "u64 0x1_0000_0041"),
            (41, "u64 0x1_0000_0000"),
            (42, "i64 0x1_0000_0041"),
        )

        with tempfile.TemporaryDirectory(prefix="kova_r35_char_cast_") as td:
            tmp_dir = Path(td)
            src = tmp_dir / "char_cast.kova"
            src.write_text(RUNTIME_PROGRAM, encoding="utf-8")

            for opt in OPT_LEVELS:
                exe = tmp_dir / f"char_cast_o{opt}{EXE}"
                build = subprocess.run(
                    [
                        str(KOVA),
                        "build",
                        str(src),
                        "--backend=llvm",
                        f"--opt={opt}",
                        "--verify-llvm",
                        "-o",
                        str(exe),
                    ],
                    env=self._build_env(tmp_dir),
                    text=True,
                    capture_output=True,
                    timeout=120,
                )
                self.assertEqual(
                    build.returncode,
                    0,
                    f"build failed at --opt={opt}:\n{build.stdout}\n{build.stderr}",
                )

                for case_id, label in valid_cases:
                    with self.subTest(opt=opt, case=label):
                        res = self._run_case(exe, case_id)
                        out = (res.stdout + res.stderr).decode("utf-8", errors="replace")
                        self.assertEqual(
                            res.returncode,
                            0,
                            f"expected success for {label} at --opt={opt}, got rc={res.returncode}: {out}",
                        )

                for case_id, label in trap_cases:
                    with self.subTest(opt=opt, case=label):
                        res = self._run_case(exe, case_id)
                        out = (res.stdout + res.stderr).decode("utf-8", errors="replace")
                        self.assertNotEqual(
                            res.returncode,
                            0,
                            f"expected trap for {label} at --opt={opt}, but exited 0",
                        )
                        self.assertIn(
                            TRAP_MSG,
                            out,
                            f"missing trap message for {label} at --opt={opt}: {out!r}",
                        )

    def test_fast_paths_emit_no_unicode_trap_in_ir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_r35_char_ir_") as td:
            tmp_dir = Path(td)
            src = tmp_dir / "char_ir.kova"
            src.write_text(IR_INVARIANT_PROGRAM, encoding="utf-8")
            exe = tmp_dir / f"char_ir{EXE}"

            build = subprocess.run(
                [
                    str(KOVA),
                    "build",
                    str(src),
                    "--backend=llvm",
                    "--opt=0",
                    "--verify-llvm",
                    "--emit-llvm",
                    "-o",
                    str(exe),
                ],
                env=self._build_env(tmp_dir),
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

            ir = build.stdout
            if "define " not in ir:
                ll_files = sorted(tmp_dir.glob("*.ll"))
                ir = "\n".join(p.read_text(encoding="utf-8") for p in ll_files)
            self.assertIn("define ", ir, "--emit-llvm produced no LLVM IR")

            for fast_fn in ("char_id_fast", "i32_to_u32_fast", "u32_to_i32_fast"):
                fn_ir = _extract_fn_ir(ir, fast_fn)
                self.assertNotIn(
                    "keel_trap_with_kind",
                    fn_ir,
                    f"{fast_fn} should stay on fast path without trap:\n{fn_ir}",
                )

            for checked_fn in ("u32_to_char_checked", "i32_to_char_checked", "u64_to_char_checked"):
                fn_ir = _extract_fn_ir(ir, checked_fn)
                self.assertIn(
                    "keel_trap_with_kind",
                    fn_ir,
                    f"{checked_fn} must emit Unicode scalar trap check:\n{fn_ir}",
                )

            u64_ir = _extract_fn_ir(ir, "u64_to_char_checked")
            cmp_pos = u64_ir.find("icmp ugt i64")
            trunc_pos = u64_ir.find("trunc i64")
            self.assertNotEqual(cmp_pos, -1, f"expected full-width i64 range check:\n{u64_ir}")
            self.assertNotEqual(trunc_pos, -1, f"expected truncation to i32 after check:\n{u64_ir}")
            self.assertLess(
                cmp_pos,
                trunc_pos,
                f"wide integer must be validated before truncation to i32:\n{u64_ir}",
            )


if __name__ == "__main__":
    unittest.main()
