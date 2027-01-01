"""Regression tests for HIR borrow soundness/overflow, const remainder overflow,
char witness hex formatting, and flat match i64::MIN lowering.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2]


def _compiler_exe() -> Path:
    if "KOVA_BIN" in os.environ:
        return Path(os.environ["KOVA_BIN"]).resolve()
    exe_name = "kova.exe" if os.name == "nt" else "kova"
    return (ROOT / "build" / exe_name).resolve()


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("Z3_BIN", None)
    env["NO_COLOR"] = "1"
    env["KOVA_NO_CACHE"] = "1"
    env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
    env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))
    return env


def _run_kova(args: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(_compiler_exe()), *args],
        cwd=cwd,
        env=_base_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _check_json(name: str, src: str, workdir: Path) -> tuple[subprocess.CompletedProcess, list[dict]]:
    sub = workdir / name
    sub.mkdir(parents=True, exist_ok=True)
    p = sub / f"{name}.kova"
    p.write_text(src, encoding="utf-8", newline="\n")
    proc = _run_kova(["check", "--format=json", str(p)], cwd=sub)
    out = proc.stdout.strip()
    if not out:
        raise AssertionError(
            f"{name}: empty json output (rc={proc.returncode}): stderr={proc.stderr}"
        )
    report = json.loads(out)
    diags: list[dict] = []
    if "targets" in report:
        for target in report["targets"]:
            diags.extend(target.get("diagnostics", []))
    else:
        diags.extend(report.get("diagnostics", []))
    return proc, diags


class HirBorrowConstPatternPirFixesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workdir = Path(self._tmp.name)

    # ── FINDING-1: Cast truncation soundness & checked const-index arithmetic ──

    def test_cast_truncation_alias_reports_e0944(self) -> None:
        src = """
fn swap_two(mut a: i32, mut b: i32) {
    a = 1
    b = 2
}

fn bad_u8_wrap() {
    let mut arr: [i32; 4] = [0, 0, 0, 0]
    swap_two(mut arr[0], mut arr[(256 as i32) as u8])
}
"""
        proc, diags = _check_json("cast_trunc_u8_wrap", src, self.workdir)
        self.assertNotEqual(proc.returncode, 0)
        codes = [d.get("code") for d in diags]
        self.assertEqual(codes, ["E0944"], diags)

    def test_cast_neg_signed_to_unsigned_alias_reports_e0944(self) -> None:
        src = """
fn swap_two(mut a: i32, mut b: i32) {
    a = 1
    b = 2
}

fn bad_neg_to_u8() {
    let mut arr: [i32; 256] = [0; 256]
    swap_two(mut arr[255], mut arr[(-1 as i32) as u8])
}
"""
        proc, diags = _check_json("cast_neg_to_u8", src, self.workdir)
        self.assertNotEqual(proc.returncode, 0)
        codes = [d.get("code") for d in diags]
        self.assertEqual(codes, ["E0944"], diags)

    def test_lossless_cast_disjoint_index_has_empty_diagnostics(self) -> None:
        src = """
fn swap_two(mut a: i32, mut b: i32) {
    a = 1
    b = 2
}

fn good_lossless_cast() {
    let mut arr: [i32; 4] = [0, 0, 0, 0]
    swap_two(mut arr[0], mut arr[(1 as i32) as u8])
}
"""
        proc, diags = _check_json("cast_lossless_ok", src, self.workdir)
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr} diags={diags}")
        self.assertEqual(diags, [])

    def test_const_index_and_inclusive_slice_overflow_do_not_trap_compiler(self) -> None:
        src = """
fn no_compiler_trap(arr: []mut i32) {
    let _ = arr[0..=9223372036854775807]
    let _ = arr[-(-9223372036854775807 - 1)]
    let _ = arr[10000000000 * 10000000000]
}
"""
        proc, _diags = _check_json("const_index_overflow_no_trap", src, self.workdir)
        self.assertGreaterEqual(proc.returncode, 0, f"compiler trapped: {proc.stderr}")

    # ── FINDING-2: Mutable subslice split point & fail-closed depth bound ─────

    def test_mutable_subslice_split_point_reports_e0944(self) -> None:
        src = """
fn reset(mut m: i64) -> i64 {
    m = 0
    return 0
}

fn use_slices(a: []mut i32, _u: i64, b: []mut i32) {
    a[0] = 1
    b[0] = 2
}

fn bad_split(arr: []mut i32) {
    let mut mid: i64 = 2
    use_slices(arr[0..mid], reset(mut mid), arr[mid..4])
}
"""
        proc, diags = _check_json("mut_subslice_split", src, self.workdir)
        self.assertNotEqual(proc.returncode, 0)
        codes = [d.get("code") for d in diags]
        self.assertIn("E0944", codes, diags)
        self.assertTrue(
            any(
                d.get("code") == "E0944"
                and "overlapping exclusive `mut` arguments" in d.get("message", "")
                for d in diags
            ),
            diags,
        )

    def test_mutable_subslice_equal_start_subindex_reports_e0944(self) -> None:
        src = """
fn bump(mut m: i64) -> i64 {
    m = 1
    return 0
}

fn use_two(mut a: i32, _u: i64, mut b: i32) {
    a = 1
    b = 2
}

fn bad_equal_start(arr: []mut i32) {
    let mut mid: i64 = 0
    use_two(mut arr[mid..][1], bump(mut mid), mut arr[mid..][0])
}
"""
        proc, diags = _check_json("mut_subslice_equal_start", src, self.workdir)
        self.assertNotEqual(proc.returncode, 0)
        codes = [d.get("code") for d in diags]
        self.assertEqual(codes, ["E0944"], diags)

    def test_deep_mutable_subslice_expr_fail_closed_reports_e0944(self) -> None:
        deep_expr = "mid"
        for _ in range(18):
            deep_expr = f"({deep_expr} + 0)"
        src = f"""
fn reset(mut m: i64) -> i64 {{
    m = 0
    return 0
}}

fn use_slices(a: []mut i32, _u: i64, b: []mut i32) {{
    a[0] = 1
    b[0] = 2
}}

fn bad_deep_split(arr: []mut i32) {{
    let mut mid: i64 = 2
    use_slices(arr[0..{deep_expr}], reset(mut mid), arr[{deep_expr}..4])
}}
"""
        proc, diags = _check_json("deep_mut_subslice", src, self.workdir)
        self.assertNotEqual(proc.returncode, 0)
        codes = [d.get("code") for d in diags]
        self.assertIn("E0944", codes, diags)
        self.assertTrue(
            any(
                d.get("code") == "E0944"
                and "overlapping exclusive `mut` arguments" in d.get("message", "")
                for d in diags
            ),
            diags,
        )

    def test_immutable_split_and_open_inplace_advance_have_empty_diagnostics(self) -> None:
        src = """
fn use_slices(a: []mut i32, b: []mut i32) {
    a[0] = 1
    b[0] = 2
}

fn good_immutable_split(arr: []mut i32) {
    let mid: i64 = 2
    use_slices(arr[0..mid], arr[mid..4])
}

fn good_open_inplace_advance(mut s: []mut i32) -> []mut i32 {
    let mid: i64 = 1
    let head = s[..mid]
    s = s[mid..]
    head[0] = 7
    return s
}
"""
        proc, diags = _check_json("immut_split_and_open_advance", src, self.workdir)
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr} diags={diags}")
        self.assertEqual(diags, [])

    # ── FINDING-3: Flat match i64::MIN lowering without compiler trap ─────────

    def test_flat_match_i64_min_end_to_end(self) -> None:
        src = """
fn is_i64_min(x: i64) -> bool {
    match x {
        -9223372036854775808 => true,
        _ => false,
    }
}

fn is_i32_min(x: i32) -> bool {
    match x {
        -2147483648 => true,
        _ => false,
    }
}

fn is_i64_max(x: i64) -> bool {
    match x {
        9223372036854775807 => true,
        _ => false,
    }
}

fn main() -> i64 {
    let min64: i64 = -9223372036854775807 - 1
    let max64: i64 = 9223372036854775807
    let min32: i32 = -2147483647 - 1
    assert(is_i64_min(min64))
    assert(!is_i64_min(min64 + 1))
    assert(!is_i64_min(0))
    assert(!is_i64_min(max64))
    assert(is_i32_min(min32))
    assert(!is_i32_min(min32 + 1))
    assert(is_i64_max(max64))
    assert(!is_i64_max(min64))
    return 0
}
"""
        sub = self.workdir / "flat_match_i64_min"
        sub.mkdir(parents=True, exist_ok=True)
        p = sub / "main.kova"
        p.write_text(src, encoding="utf-8", newline="\n")
        proc = _run_kova(["run", str(p)], cwd=sub)
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")

    # ── FINDING-4: Const remainder INT_MIN % -1 overflow across all widths ────

    def test_const_export_remainder_overflow_all_signed_widths(self) -> None:
        cases = [
            ("rem_i8", "const BAD: i8 = (-127 - 1) % -1\nfn main() -> i64 { return 0 }\n"),
            ("rem_i16", "const BAD: i16 = (-32767 - 1) % -1\nfn main() -> i64 { return 0 }\n"),
            ("rem_i32", "const BAD: i32 = (-2147483647 - 1) % -1\nfn main() -> i64 { return 0 }\n"),
            ("rem_i64", "const BAD: i64 = (-9223372036854775807 - 1) % -1\nfn main() -> i64 { return 0 }\n"),
            (
                "rem_i128",
                "const BAD: i128 = (-170141183460469231731687303715884105727 - 1) % -1\n"
                "fn main() -> i64 { return 0 }\n",
            ),
        ]
        for name, src in cases:
            with self.subTest(case=name):
                proc, diags = _check_json(f"const_{name}", src, self.workdir)
                self.assertNotEqual(proc.returncode, 0)
                self.assertTrue(
                    any(
                        "integer overflow in constant remainder" in d.get("message", "")
                        for d in diags
                    ),
                    f"{name}: expected constant remainder overflow diagnostic, got {diags}",
                )

    def test_const_fn_remainder_overflow_all_signed_widths_and_valid_cases(self) -> None:
        bad_cases = [
            ("cfn_i8", "const fn r(a: i8, b: i8) -> i8 { return a % b }\nconst X: i8 = r(-128, -1)\n"),
            ("cfn_i16", "const fn r(a: i16, b: i16) -> i16 { return a % b }\nconst X: i16 = r(-32768, -1)\n"),
            ("cfn_i32", "const fn r(a: i32, b: i32) -> i32 { return a % b }\nconst X: i32 = r(-2147483648, -1)\n"),
            (
                "cfn_i64",
                "const fn r(a: i64, b: i64) -> i64 { return a % b }\n"
                "const X: i64 = r(-9223372036854775807 - 1, -1)\n",
            ),
        ]
        for name, src in bad_cases:
            with self.subTest(case=name):
                proc, diags = _check_json(name, src, self.workdir)
                self.assertNotEqual(proc.returncode, 0)
                self.assertTrue(
                    any("overflow" in d.get("message", "").lower() for d in diags),
                    f"{name}: expected overflow diagnostic, got {diags}",
                )

        valid_src = """
const fn rem8(a: i8, b: i8) -> i8 { return a % b }
const OK_1: i8 = rem8(-127, -1)
const OK_2: i8 = rem8(-128, 2)
const OK_3: i8 = -127 % -1
const OK_4: i8 = (-127 - 1) % 2

fn main() -> i64 {
    assert_eq(OK_1, 0)
    assert_eq(OK_2, 0)
    assert_eq(OK_3, 0)
    assert_eq(OK_4, 0)
    return 0
}
"""
        proc, diags = _check_json("const_rem_valid_check", valid_src, self.workdir)
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr} diags={diags}")
        self.assertEqual(diags, [])

        sub = self.workdir / "const_rem_valid_run"
        sub.mkdir(parents=True, exist_ok=True)
        p = sub / "main.kova"
        p.write_text(valid_src, encoding="utf-8", newline="\n")
        run_proc = _run_kova(["run", str(p)], cwd=sub)
        self.assertEqual(run_proc.returncode, 0, run_proc.stderr)

    # ── FINDING-5: Hex formatting in char exhaustiveness witness diagnostics ──

    def test_char_witness_hex_escape_exact_formatting_and_match_roundtrip(self) -> None:
        # 1. Direct unit test of pat_fmt_char_code for U+4E2D, U+001B, U+10FFFF, and ASCII escapes.
        unit_test = ROOT / "compiler/tests/pat_fmt_char_code_test.kova"
        run_proc = _run_kova(["run", str(unit_test)], cwd=ROOT)
        self.assertEqual(
            run_proc.returncode,
            0,
            f"pat_fmt_char_code_test failed: stdout={run_proc.stdout}\nstderr={run_proc.stderr}",
        )

        # 2. End-to-end E0846 diagnostic check + roundtrip fix to empty diagnostics.
        cases = [
            ("non_ascii_u4e2d", f"'{chr(0x4E2D)}'"),
            ("control_u1b", f"'{chr(0x1B)}'"),
            ("max_u10ffff", f"'{chr(0x10FFFF)}'"),
        ]
        for name, char_lit in cases:
            with self.subTest(case=name):
                missing_src = f"""
fn classify(c: char) -> i64 {{
    return match c {{
        {char_lit} => 1,
    }}
}}
"""
                proc, diags = _check_json(f"char_missing_{name}", missing_src, self.workdir)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(len(diags), 1, diags)
                self.assertEqual(diags[0].get("code"), "E0846", diags)
                self.assertEqual(
                    diags[0].get("message"),
                    "non-exhaustive match: missing witness: 'a', 'b', 'c', ...",
                )

                fixed_src = f"""
fn classify(c: char) -> i64 {{
    return match c {{
        {char_lit} => 1,
        _ => 2,
    }}
}}
"""
                fixed_proc, fixed_diags = _check_json(f"char_fixed_{name}", fixed_src, self.workdir)
                self.assertEqual(fixed_proc.returncode, 0, f"stderr={fixed_proc.stderr} diags={fixed_diags}")
                self.assertEqual(fixed_diags, [])


if __name__ == "__main__":
    unittest.main()
