"""Win64 direct-strict scalar ops: wrapping intops and integer-to-char casts.

Run on native x86_64 Windows:
    KOVA_BIN="$PWD/build/kova" python3 tests/cli/test_r35_win64_scalar_ops.py
"""

from __future__ import annotations

import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
IS_NATIVE_WIN64 = os.name == "nt" and platform.machine().lower() in ("amd64", "x86_64")


def _resolve_kova_bin() -> Path:
    configured = os.environ.get("KOVA_BIN")
    if configured:
        candidate = Path(configured)
        if candidate.is_file():
            return candidate.resolve()
        if os.name == "nt" and candidate.suffix.lower() != ".exe":
            exe = candidate.with_suffix(".exe")
            if exe.is_file():
                return exe.resolve()
        return candidate.resolve()
    default_name = "kova.exe" if os.name == "nt" else "kova"
    return (ROOT / "build" / default_name).resolve()


KOVA = _resolve_kova_bin()


def _find_objdump() -> str | None:
    for candidate in (
        shutil.which("llvm-objdump"),
        "/opt/homebrew/opt/llvm/bin/llvm-objdump",
        "/usr/local/opt/llvm/bin/llvm-objdump",
        shutil.which("objdump"),
    ):
        if candidate and Path(candidate).exists():
            return str(candidate)
    return None


WRAPPING_ALL_WIDTHS_SOURCE = """\
fn wadd_i8(a: i8, b: i8) -> i8 { return a.wrapping_add(b) }
fn wsub_i8(a: i8, b: i8) -> i8 { return a.wrapping_sub(b) }
fn wmul_i8(a: i8, b: i8) -> i8 { return a.wrapping_mul(b) }

fn wadd_u8(a: u8, b: u8) -> u8 { return a.wrapping_add(b) }
fn wsub_u8(a: u8, b: u8) -> u8 { return a.wrapping_sub(b) }
fn wmul_u8(a: u8, b: u8) -> u8 { return a.wrapping_mul(b) }

fn wadd_i16(a: i16, b: i16) -> i16 { return a.wrapping_add(b) }
fn wsub_i16(a: i16, b: i16) -> i16 { return a.wrapping_sub(b) }
fn wmul_i16(a: i16, b: i16) -> i16 { return a.wrapping_mul(b) }

fn wadd_u16(a: u16, b: u16) -> u16 { return a.wrapping_add(b) }
fn wsub_u16(a: u16, b: u16) -> u16 { return a.wrapping_sub(b) }
fn wmul_u16(a: u16, b: u16) -> u16 { return a.wrapping_mul(b) }

fn wadd_i32(a: i32, b: i32) -> i32 { return a.wrapping_add(b) }
fn wsub_i32(a: i32, b: i32) -> i32 { return a.wrapping_sub(b) }
fn wmul_i32(a: i32, b: i32) -> i32 { return a.wrapping_mul(b) }

fn wadd_u32(a: u32, b: u32) -> u32 { return a.wrapping_add(b) }
fn wsub_u32(a: u32, b: u32) -> u32 { return a.wrapping_sub(b) }
fn wmul_u32(a: u32, b: u32) -> u32 { return a.wrapping_mul(b) }

fn wadd_i64(a: i64, b: i64) -> i64 { return a.wrapping_add(b) }
fn wsub_i64(a: i64, b: i64) -> i64 { return a.wrapping_sub(b) }
fn wmul_i64(a: i64, b: i64) -> i64 { return a.wrapping_mul(b) }

fn wadd_u64(a: u64, b: u64) -> u64 { return a.wrapping_add(b) }
fn wsub_u64(a: u64, b: u64) -> u64 { return a.wrapping_sub(b) }
fn wmul_u64(a: u64, b: u64) -> u64 { return a.wrapping_mul(b) }

fn main() -> i64 {
    // i8
    if wadd_i8(127, 1) != -128 { return 1 }
    if wadd_i8(-100, -50) != 106 { return 2 }
    if wsub_i8(-128, 1) != 127 { return 3 }
    if wmul_i8(-128, -1) != -128 { return 4 }
    if wmul_i8(16, 16) != 0 { return 5 }

    // u8
    if wadd_u8(255, 1) != 0 { return 6 }
    if wsub_u8(0, 1) != 255 { return 7 }
    if wmul_u8(200, 2) != 144 { return 8 }
    if wmul_u8(255, 255) != 1 { return 9 }

    // i16
    if wadd_i16(32767, 1) != -32768 { return 10 }
    if wsub_i16(-32768, 1) != 32767 { return 11 }
    if wmul_i16(-32768, -1) != -32768 { return 12 }
    if wmul_i16(256, 256) != 0 { return 13 }

    // u16
    if wadd_u16(65535, 1) != 0 { return 14 }
    if wsub_u16(0, 1) != 65535 { return 15 }
    if wmul_u16(40000, 2) != 14464 { return 16 }
    if wmul_u16(65535, 65535) != 1 { return 17 }

    // i32
    if wadd_i32(2147483647, 1) != -2147483648 { return 18 }
    if wsub_i32(-2147483648, 1) != 2147483647 { return 19 }
    if wmul_i32(-2147483648, -1) != -2147483648 { return 20 }
    if wmul_i32(65536, 65536) != 0 { return 21 }

    // u32
    if wadd_u32(4294967295, 1) != 0 { return 22 }
    if wsub_u32(0, 1) != 4294967295 { return 23 }
    if wmul_u32(2147483649, 2) != 2 { return 24 }
    if wmul_u32(4294967295, 4294967295) != 1 { return 25 }

    // i64
    let i64_min: i64 = -9223372036854775807 - 1
    let i64_max: i64 = 9223372036854775807
    if wadd_i64(i64_max, 1) != i64_min { return 26 }
    if wsub_i64(i64_min, 1) != i64_max { return 27 }
    if wmul_i64(i64_min, -1) != i64_min { return 28 }
    if wmul_i64(4294967296, 4294967296) != 0 { return 29 }

    // u64
    let u64_max: u64 = 18446744073709551615
    if wadd_u64(u64_max, 1) != 0 { return 30 }
    if wsub_u64(0, 1) != u64_max { return 31 }
    if wmul_u64(u64_max, 2) != 18446744073709551614 { return 32 }
    if wmul_u64(u64_max, u64_max) != 1 { return 33 }

    println("wrapping-ok")
    return 0
}
"""


VALID_CHAR_AND_BITCAST_SOURCE = """\
fn from_u8(x: u8) -> char { return builtin.lossy_to[char](x) }
fn from_i8(x: i8) -> char { return builtin.lossy_to[char](x) }
fn from_u16(x: u16) -> char { return builtin.lossy_to[char](x) }
fn from_i16(x: i16) -> char { return builtin.lossy_to[char](x) }
fn from_u32(x: u32) -> char { return builtin.lossy_to[char](x) }
fn from_i32(x: i32) -> char { return builtin.lossy_to[char](x) }
fn from_u64(x: u64) -> char { return builtin.lossy_to[char](x) }
fn from_i64(x: i64) -> char { return builtin.lossy_to[char](x) }
fn raw_bitcast(x: u32) -> char { return builtin.bitcast[char](x) }

fn to_u32(c: char) -> u32 { return builtin.lossy_to[u32](c) }

fn main() -> i64 {
    if to_u32(from_u8(0)) != 0 { return 1 }
    if to_u32(from_u8(255)) != 255 { return 2 }
    if to_u32(from_i8(0)) != 0 { return 3 }
    if to_u32(from_i8(65)) != 65 { return 4 }
    if to_u32(from_u16(0xD7FF)) != 0xD7FF { return 5 }
    if to_u32(from_u16(0xE000)) != 0xE000 { return 6 }
    if to_u32(from_i16(32767)) != 32767 { return 7 }
    if to_u32(from_u32(0)) != 0 { return 8 }
    if to_u32(from_u32(0xD7FF)) != 0xD7FF { return 9 }
    if to_u32(from_u32(0xE000)) != 0xE000 { return 10 }
    if to_u32(from_u32(0x10FFFF)) != 0x10FFFF { return 11 }
    if to_u32(from_i32(0x10FFFF)) != 0x10FFFF { return 12 }
    if to_u32(from_u64(0x10FFFF)) != 0x10FFFF { return 13 }
    if to_u32(from_i64(0xE000)) != 0xE000 { return 14 }

    // BITCAST must preserve raw bit reinterpretation without Unicode validation.
    let raw = raw_bitcast(0xD800)
    if builtin.bitcast[u32](raw) != 0xD800 { return 15 }

    println("char-valid-ok")
    return 0
}
"""


@unittest.skipUnless(IS_NATIVE_WIN64, "requires native x64 Windows")
class Win64ScalarOpsTest(unittest.TestCase):
    def _temp_dir(self) -> tempfile.TemporaryDirectory[str]:
        build_dir = ROOT / "build"
        if build_dir.is_dir():
            return tempfile.TemporaryDirectory(prefix="r35-win64-", dir=build_dir)
        return tempfile.TemporaryDirectory(prefix="r35-win64-")

    def _build(
        self,
        work: Path,
        source: str,
        backend: str,
    ) -> tuple[subprocess.CompletedProcess[bytes], Path]:
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to compiler binary: {KOVA}")
        src = work / "case.kova"
        src.write_text(source, encoding="utf-8")
        exe = work / f"{backend.replace('-', '_')}.exe"
        env = dict(os.environ, KOVA_NO_CACHE="1")
        build = subprocess.run(
            [str(KOVA), "build", str(src), f"--backend={backend}", "-o", str(exe)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            timeout=250,
            check=False,
        )
        return build, exe

    def _compare(
        self,
        source: str,
        expected_status: int,
        expected_stdout: bytes = b"",
        *,
        trap_substr: bytes | None = None,
    ) -> None:
        with self._temp_dir() as tmp:
            work = Path(tmp)
            reference = None
            for backend in ("llvm", "direct-strict"):
                build, exe = self._build(work, source, backend)
                self.assertEqual(
                    build.returncode,
                    0,
                    f"build failed for --backend={backend}\n"
                    f"stdout:\n{build.stdout.decode(errors='replace')}\n"
                    f"stderr:\n{build.stderr.decode(errors='replace')}",
                )
                result = subprocess.run(
                    [str(exe)],
                    cwd=work,
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                norm_stdout = result.stdout.replace(b"\r\n", b"\n")
                if backend == "llvm":
                    reference = result
                    self.assertEqual(
                        result.returncode,
                        expected_status,
                        result.stderr.decode(errors="replace"),
                    )
                    self.assertEqual(norm_stdout, expected_stdout)
                    if trap_substr is not None:
                        self.assertIn(b"runtime trap", result.stderr)
                        self.assertIn(trap_substr, result.stderr)
                else:
                    assert reference is not None
                    self.assertEqual(
                        (result.returncode, norm_stdout),
                        (reference.returncode, reference.stdout.replace(b"\r\n", b"\n")),
                        f"direct-strict diverged from llvm: {result.stderr.decode(errors='replace')}",
                    )
                    if trap_substr is not None:
                        self.assertIn(b"runtime trap", result.stderr)
                        self.assertIn(trap_substr, result.stderr)
                        self.assertEqual(result.stderr, reference.stderr)

    def test_wrapping_add_sub_mul_all_widths(self) -> None:
        self._compare(WRAPPING_ALL_WIDTHS_SOURCE, 0, b"wrapping-ok\n")

    def test_checked_arithmetic_still_traps(self) -> None:
        cases = [
            ("i8_add", "fn f(a: i8, b: i8) -> i8 { return a + b } fn main() -> i64 { return builtin.to[i64](f(127, 1)) }"),
            ("u8_sub", "fn f(a: u8, b: u8) -> u8 { return a - b } fn main() -> i64 { return builtin.to[i64](f(0, 1)) }"),
            ("i32_add", "fn f(a: i32, b: i32) -> i32 { return a + b } fn main() -> i64 { return builtin.to[i64](f(2147483647, 1)) }"),
            ("i64_add", "fn f(a: i64, b: i64) -> i64 { return a + b } fn main() -> i64 { return f(9223372036854775807, 1) }"),
            ("i64_sub", "fn f(a: i64, b: i64) -> i64 { return a - b } fn main() -> i64 { let m: i64 = -9223372036854775807 - 1 return f(m, 1) }"),
            ("i64_mul", "fn f(a: i64, b: i64) -> i64 { return a * b } fn main() -> i64 { let m: i64 = -9223372036854775807 - 1 return f(m, -1) }"),
        ]
        for label, source in cases:
            with self.subTest(case=label):
                self._compare(source, 101, trap_substr=b"arithmetic overflow")

    def test_valid_char_casts_and_bitcast(self) -> None:
        self._compare(VALID_CHAR_AND_BITCAST_SOURCE, 0, b"char-valid-ok\n")

    def test_invalid_char_casts_trap(self) -> None:
        cases = [
            ("u32_surrogate_lo", "u32", "0xD800"),
            ("u32_surrogate_mid", "u32", "0xDABC"),
            ("u32_surrogate_hi", "u32", "0xDFFF"),
            ("u32_above_max", "u32", "0x110000"),
            ("u32_max", "u32", "0xFFFFFFFF"),
            ("i32_neg", "i32", "-1"),
            ("i32_surrogate", "i32", "0xD800"),
            ("i32_above_max", "i32", "0x110000"),
            ("u16_surrogate_lo", "u16", "0xD800"),
            ("u16_surrogate_hi", "u16", "0xDFFF"),
            ("i16_neg", "i16", "-1"),
            ("i8_neg", "i8", "-1"),
            ("i64_neg", "i64", "-1"),
            ("i64_above_max", "i64", "0x110000"),
            ("i64_high_bits_set", "i64", "0x100000041"),
            ("u64_above_max", "u64", "0x110000"),
            ("u64_high_bits_set", "u64", "0x100000041"),
        ]
        for label, src_ty, literal in cases:
            with self.subTest(case=label):
                source = (
                    f"fn cast_ch(x: {src_ty}) -> char {{ return builtin.lossy_to[char](x) }}\n"
                    f"fn main() -> i64 {{\n"
                    f"    let c = cast_ch({literal})\n"
                    f"    return builtin.to[i64](builtin.lossy_to[u32](c))\n"
                    f"}}\n"
                )
                self._compare(
                    source,
                    101,
                    trap_substr=b"invalid unicode scalar value in char cast",
                )

    def test_packed16_niche_option_zero_bytes_preserves_adjacent_sentinel(self) -> None:
        self._compare(WIN64_NICHE_ZERO_BYTES_STRUCT_SOURCE, 0, b"win64-packed16-ok\n")

    def test_array16_option_bool_zero_bytes_preserves_adjacent_sentinel(self) -> None:
        self._compare(WIN64_NICHE_ZERO_BYTES_ARRAY_SOURCE, 0, b"win64-opt-array-ok\n")

    def test_unimplemented_intop_rejects_direct_strict_without_silent_degradation(self) -> None:
        cases = [
            (
                "saturating_add",
                "fn sat(a: u8, b: u8) -> u8 { return a.saturating_add(b) }\n"
                "fn main() -> i64 { return builtin.to[i64](sat(250, 20)) }\n",
                255,
            ),
            (
                "saturating_sub",
                "fn sat(a: u8, b: u8) -> u8 { return a.saturating_sub(b) }\n"
                "fn main() -> i64 { return builtin.to[i64](sat(5, 20)) }\n",
                0,
            ),
            (
                "rotl",
                "fn rot(a: u32, n: u32) -> u32 { return builtin.rotl(a, n) }\n"
                "fn main() -> i64 { if rot(0x80000001, 1) == 3 { return 0 } return 1 }\n",
                0,
            ),
        ]
        for label, source, expected_exit in cases:
            with self.subTest(case=label):
                with self._temp_dir() as tmp:
                    work = Path(tmp)
                    strict_build, _ = self._build(work, source, "direct-strict")
                    self.assertNotEqual(
                        strict_build.returncode,
                        0,
                        f"unimplemented INTOP {label} unexpectedly compiled under direct-strict",
                    )
                    self.assertIn(
                        b"Win64 intop",
                        strict_build.stderr + strict_build.stdout,
                    )

                    # Under fallback-enabled direct and llvm, both must produce the exact same result.
                    outputs = {}
                    for backend in ("llvm", "direct"):
                        build, exe = self._build(work, source, backend)
                        self.assertEqual(
                            build.returncode,
                            0,
                            f"{label} failed under {backend}: {build.stderr.decode(errors='replace')}",
                        )
                        run = subprocess.run([str(exe)], cwd=work, capture_output=True, timeout=15, check=False)
                        outputs[backend] = run.returncode
                    self.assertEqual(outputs["llvm"], expected_exit)
                    self.assertEqual(outputs["direct"], outputs["llvm"])



WIN64_NICHE_ZERO_BYTES_STRUCT_SOURCE = """\
struct Packed16 {
    a: i64,
    b: i32,
    c: u16,
    d: u8,
    opt: Option[bool],
}

fn check_packed16(x: i64) -> i64 {
    let sentinel: u64 = 0x1122334455667788
    let p = Packed16 { a: x, b: 2, c: 3, d: 4, opt: None }
    let sentinel2: u64 = 0x1122334455667788
    if sentinel != 0x1122334455667788 { return 1 }
    if sentinel2 != 0x1122334455667788 { return 2 }
    if p.opt.is_some() { return 3 }
    if p.a != x || p.b != 2 || p.c != 3 || p.d != 4 { return 4 }
    return 0
}

fn main() -> i64 {
    let rc = check_packed16(42)
    if rc != 0 { return rc }
    println("win64-packed16-ok")
    return 0
}
"""

WIN64_NICHE_ZERO_BYTES_ARRAY_SOURCE = """\
struct OptArrayHolder {
    lead: u8,
    arr: [16]Option[bool],
}

fn check_opt_bool_array() -> i64 {
    let sentinel: u64 = 0x1122334455667788
    let holder = OptArrayHolder {
        lead: 7,
        arr: [
            None, None, None, None, None, None, None, None,
            None, None, None, None, None, None, None, None,
        ],
    }
    let sentinel2: u64 = 0x1122334455667788
    if sentinel != 0x1122334455667788 { return 1 }
    if sentinel2 != 0x1122334455667788 { return 2 }
    if holder.lead != 7 { return 3 }
    let mut i: i64 = 0
    while i < 16 {
        if holder.arr[i].is_some() { return 4 + i }
        i += 1
    }
    return 0
}

fn main() -> i64 {
    let rc = check_opt_bool_array()
    if rc != 0 { return rc }
    println("win64-opt-array-ok")
    return 0
}
"""


class R35Win64NicheZeroBytesCrossTests(unittest.TestCase):
    def test_narrow_option_bool_zeroing_uses_byte_store_not_qword(self) -> None:
        objdump = _find_objdump()
        for label, source in [
            ("packed16", WIN64_NICHE_ZERO_BYTES_STRUCT_SOURCE),
            ("array16", WIN64_NICHE_ZERO_BYTES_ARRAY_SOURCE),
        ]:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory(prefix=f"r35-win64-zbytes-{label}-") as td:
                    work = Path(td)
                    src = work / "main.kova"
                    obj = work / "main.obj"
                    src.write_text(source, encoding="utf-8")
                    env = dict(os.environ, KOVA_NO_CACHE="1")
                    build = subprocess.run(
                        [
                            str(KOVA),
                            "build",
                            "--opt=0",
                            "--emit-obj",
                            "--backend=direct-strict",
                            "--target=x86_64-pc-windows-msvc",
                            str(src),
                            "-o",
                            str(obj),
                        ],
                        cwd=work,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    self.assertEqual(build.returncode, 0, build.stderr)
                    self.assertTrue(obj.is_file() and obj.stat().st_size > 0)
                    if objdump:
                        dis = subprocess.run(
                            [objdump, "-d", "-M", "intel", str(obj)],
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertEqual(dis.returncode, 0, dis.stderr)
                        # Narrow 1-byte Option[bool] field/elements must zero with BYTE PTR, never unaligned QWORD PTR.
                        self.assertRegex(
                            dis.stdout,
                            re.compile(r"\bbyte\s+ptr\s+\[rsp\s*\+", re.IGNORECASE),
                        )
                        # No unaligned qword store at offset % 8 != 0 (such as +0xf for `opt` or +1..+7 for `arr`).
                        for m in re.finditer(
                            r"\bmov\s+qword\s+ptr\s+\[rsp\s*\+\s*(0x[0-9a-fA-F]+|[0-9]+)\]\s*,\s*rax\b",
                            dis.stdout,
                            re.IGNORECASE,
                        ):
                            off = int(m.group(1), 0)
                            self.assertEqual(off % 8, 0, f"unaligned qword zero store at rsp+0x{off:x}")


if __name__ == "__main__":
    unittest.main()
