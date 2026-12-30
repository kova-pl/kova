"""Regression tests for wrapping arithmetic builtin CBPIR lowering (PR-04 / F1)."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]

CBPIR_MAGIC = 0x52504243
CBPIR_NONE = 0xFFFFFFFF

CBPIR_SEC_STRTAB = 1
CBPIR_SEC_SYMTAB = 2
CBPIR_SEC_TYPETAB = 3
CBPIR_SEC_FUNCDECLTAB = 7
CBPIR_SEC_PODTAB = 8
CBPIR_SEC_INSTTAB = 10
CBPIR_SEC_SPAN_SCOPE = 13

CBPIR_OP_CONST = 3
CBPIR_OP_ADD = 7
CBPIR_OP_SUB = 8
CBPIR_OP_MUL = 9
CBPIR_OP_CAST = 24
CBPIR_OP_NEG = 40
CBPIR_OP_INTOP = 45

CBPIR_INTOP_WRAPPING_ADD = 4
CBPIR_INTOP_WRAPPING_SUB = 5
CBPIR_INTOP_WRAPPING_MUL = 6

CBPIR_IF_NUW = 1 << 0
CBPIR_IF_NSW = 1 << 1
CBPIR_IF_UNSIGNED = 1 << 12

CBPIR_TY_I8 = 3
CBPIR_TY_I16 = 4
CBPIR_TY_I32 = 5
CBPIR_TY_I64 = 6
CBPIR_TY_I128 = 7
CBPIR_TY_U8 = 8
CBPIR_TY_U16 = 9
CBPIR_TY_U32 = 10
CBPIR_TY_U64 = 11
CBPIR_TY_U128 = 12


def _resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin)
    exe = "kova.exe" if os.name == "nt" else "kova"
    return REPO_ROOT / "build" / exe


def _run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["KOVA_NO_CACHE"] = "1"
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        env=env,
        timeout=120,
    )


def _parse_cbpir(blob: bytes) -> dict:
    if len(blob) < 64:
        raise AssertionError(f"CBPIR too small: {len(blob)} bytes")
    magic, version, header_size, total_size, dir_offset, section_count, _mod_flags = (
        struct.unpack_from("<IHHQQII", blob, 0)
    )
    if magic != CBPIR_MAGIC:
        raise AssertionError(f"bad CBPIR magic: {magic:#x}")
    if header_size != 64:
        raise AssertionError(f"unexpected header_size: {header_size}")

    sections: dict[int, tuple[int, int, int]] = {}
    for i in range(section_count):
        kind, stride, offset, count = struct.unpack_from("<IIQQ", blob, dir_offset + i * 24)
        sections[kind] = (stride, offset, count)

    _, str_off, str_cnt = sections[CBPIR_SEC_STRTAB]
    strtab = blob[str_off : str_off + str_cnt]

    sym_stride, sym_off, sym_cnt = sections[CBPIR_SEC_SYMTAB]
    symbols: list[str] = []
    for i in range(sym_cnt):
        s_off, s_len, _hash = struct.unpack_from("<IIQ", blob, sym_off + i * sym_stride)
        symbols.append(strtab[s_off : s_off + s_len].decode("utf-8", errors="replace"))

    ty_stride, ty_off, ty_cnt = sections[CBPIR_SEC_TYPETAB]
    type_kinds: list[int] = []
    for i in range(ty_cnt):
        kind = struct.unpack_from("<B", blob, ty_off + i * ty_stride)[0]
        type_kinds.append(kind)

    inst_stride, inst_off, inst_cnt = sections[CBPIR_SEC_INSTTAB]
    insts: list[dict[str, int]] = []
    for i in range(inst_cnt):
        opcode, flags, result_id, type_id, op0, op1, op2, span_id, scope_id = struct.unpack_from(
            "<HHIIIIIII", blob, inst_off + i * inst_stride
        )
        insts.append(
            {
                "opcode": opcode,
                "flags": flags,
                "result_id": result_id,
                "type_id": type_id,
                "op0": op0,
                "op1": op1,
                "op2": op2,
                "span_id": span_id,
                "scope_id": scope_id,
            }
        )

    span_stride, span_off, span_cnt = sections[CBPIR_SEC_SPAN_SCOPE]
    spans: list[dict[str, int]] = []
    for i in range(span_cnt):
        line, col, file_id = struct.unpack_from("<IHH", blob, span_off + i * span_stride)
        spans.append({"line": line, "col": col, "file_id": file_id})

    pod_stride, pod_off, pod_cnt = sections[CBPIR_SEC_PODTAB]
    pods: list[dict[str, int]] = []
    for i in range(pod_cnt):
        vals = struct.unpack_from("<12I", blob, pod_off + i * pod_stride)
        pods.append(
            {
                "fn_id": vals[0],
                "insts_start": vals[3],
                "insts_len": vals[4],
                "spans_start": vals[5],
                "spans_len": vals[6],
            }
        )

    fn_stride, fn_off, fn_cnt = sections[CBPIR_SEC_FUNCDECLTAB]
    funcs: dict[str, dict] = {}
    # Resolved call IDs index declarations, including repeated display names.
    function_names = []
    for i in range(fn_cnt):
        vals = struct.unpack_from("<10IQ", blob, fn_off + i * fn_stride)
        name_sym = vals[0]
        ret_type = vals[3]
        pod_index = vals[9]
        name = symbols[name_sym] if name_sym < len(symbols) else ""
        function_names.append(name)
        fn_insts: list[dict[str, int]] = []
        spans_start = 0
        spans_len = 0
        if pod_index != CBPIR_NONE and pod_index < len(pods):
            pod = pods[pod_index]
            start = pod["insts_start"]
            fn_insts = insts[start : start + pod["insts_len"]]
            spans_start = pod["spans_start"]
            spans_len = pod["spans_len"]
        funcs[name] = {
            "name": name,
            "ret_type": ret_type,
            "pod_index": pod_index,
            "insts": fn_insts,
            "spans_start": spans_start,
            "spans_len": spans_len,
        }

    return {
        "version": version,
        "total_size": total_size,
        "type_kinds": type_kinds,
        "spans": spans,
        "funcs": funcs,
        "function_names": function_names,
    }


def _find_func(funcs: dict[str, dict], suffix: str) -> dict:
    if suffix in funcs:
        return funcs[suffix]
    matches = [v for k, v in funcs.items() if k == suffix or k.endswith("." + suffix)]
    if len(matches) != 1:
        raise AssertionError(
            f"expected unique function matching {suffix!r}, found {[m['name'] for m in matches]}"
        )
    return matches[0]


RUNTIME_PARITY_SRC = """\
package test_r35_runtime

fn add_i8(a: i8, b: i8) -> i8 { return builtin.wrapping_add(a, b) }
fn sub_i8(a: i8, b: i8) -> i8 { return builtin.wrapping_sub(a, b) }
fn mul_i8(a: i8, b: i8) -> i8 { return builtin.wrapping_mul(a, b) }

fn add_u8(a: u8, b: u8) -> u8 { return builtin.wrapping_add(a, b) }
fn sub_u8(a: u8, b: u8) -> u8 { return builtin.wrapping_sub(a, b) }
fn mul_u8(a: u8, b: u8) -> u8 { return builtin.wrapping_mul(a, b) }

fn add_i16(a: i16, b: i16) -> i16 { return builtin.wrapping_add(a, b) }
fn sub_u16(a: u16, b: u16) -> u16 { return builtin.wrapping_sub(a, b) }
fn mul_i16(a: i16, b: i16) -> i16 { return builtin.wrapping_mul(a, b) }
fn mul_u16(a: u16, b: u16) -> u16 { return builtin.wrapping_mul(a, b) }

fn add_i32(a: i32, b: i32) -> i32 { return builtin.wrapping_add(a, b) }
fn sub_u32(a: u32, b: u32) -> u32 { return builtin.wrapping_sub(a, b) }
fn mul_i32(a: i32, b: i32) -> i32 { return builtin.wrapping_mul(a, b) }
fn mul_u32(a: u32, b: u32) -> u32 { return builtin.wrapping_mul(a, b) }

fn add_i64(a: i64, b: i64) -> i64 { return builtin.wrapping_add(a, b) }
fn sub_u64(a: u64, b: u64) -> u64 { return builtin.wrapping_sub(a, b) }
fn mul_i64(a: i64, b: i64) -> i64 { return builtin.wrapping_mul(a, b) }
fn mul_u64(a: u64, b: u64) -> u64 { return builtin.wrapping_mul(a, b) }

fn add_i128(a: i128, b: i128) -> i128 { return builtin.wrapping_add(a, b) }
fn sub_u128(a: u128, b: u128) -> u128 { return builtin.wrapping_sub(a, b) }
fn mul_i128(a: i128, b: i128) -> i128 { return builtin.wrapping_mul(a, b) }
fn mul_u128(a: u128, b: u128) -> u128 { return builtin.wrapping_mul(a, b) }

fn main() -> void {
    // 8-bit signed & unsigned (default integer constant RHS + dynamic RHS + method parity)
    let i8_max: i8 = 127
    let i8_min: i8 = -128
    builtin.assert(builtin.wrapping_add(i8_max, 1) == i8_min)
    builtin.assert(add_i8(i8_max, 1) == i8_max.wrapping_add(1))
    builtin.assert(builtin.wrapping_sub(i8_min, 1) == i8_max)
    builtin.assert(sub_i8(i8_min, 1) == i8_min.wrapping_sub(1))
    builtin.assert(builtin.wrapping_mul(i8_max, 2) == -2)
    builtin.assert(mul_i8(i8_max, 2) == i8_max.wrapping_mul(2))
    builtin.assert(builtin.wrapping_add(i8_min, -1) == i8_max)
    builtin.assert(builtin.wrapping_add(i8_min, -1) == i8_min.wrapping_add(-1))

    let u8_zero: u8 = 0
    let u8_max: u8 = 255
    builtin.assert(builtin.wrapping_add(u8_max, 1) == u8_zero)
    builtin.assert(add_u8(u8_max, 1) == u8_max.wrapping_add(1))
    builtin.assert(builtin.wrapping_sub(u8_zero, 1) == u8_max)
    builtin.assert(sub_u8(u8_zero, 1) == u8_zero.wrapping_sub(1))
    builtin.assert(builtin.wrapping_mul(u8_max, 2) == 254)
    builtin.assert(mul_u8(u8_max, 2) == u8_max.wrapping_mul(2))

    // 16-bit
    let i16_max: i16 = 32767
    let i16_min: i16 = -32768
    let u16_zero: u16 = 0
    let u16_max: u16 = 65535
    builtin.assert(builtin.wrapping_add(i16_max, 1) == i16_min)
    builtin.assert(add_i16(i16_max, 1) == i16_max.wrapping_add(1))
    builtin.assert(builtin.wrapping_sub(u16_zero, 1) == u16_max)
    builtin.assert(sub_u16(u16_zero, 1) == u16_zero.wrapping_sub(1))
    builtin.assert(builtin.wrapping_mul(i16_max, 2) == -2)
    builtin.assert(mul_i16(i16_max, 2) == i16_max.wrapping_mul(2))
    builtin.assert(builtin.wrapping_mul(u16_max, 2) == 65534)
    builtin.assert(mul_u16(u16_max, 2) == u16_max.wrapping_mul(2))

    // 32-bit
    let i32_max: i32 = 2147483647
    let i32_min: i32 = -2147483648
    let u32_zero: u32 = 0
    let u32_max: u32 = 4294967295
    builtin.assert(builtin.wrapping_add(i32_max, 1) == i32_min)
    builtin.assert(add_i32(i32_max, 1) == i32_max.wrapping_add(1))
    builtin.assert(builtin.wrapping_sub(u32_zero, 1) == u32_max)
    builtin.assert(sub_u32(u32_zero, 1) == u32_zero.wrapping_sub(1))
    builtin.assert(builtin.wrapping_mul(i32_max, 2) == -2)
    builtin.assert(mul_i32(i32_max, 2) == i32_max.wrapping_mul(2))
    builtin.assert(builtin.wrapping_add(i32_min, -1) == i32_max)
    builtin.assert(builtin.wrapping_add(i32_min, -1) == i32_min.wrapping_add(-1))
    builtin.assert(builtin.wrapping_mul(u32_max, 2) == 4294967294)
    builtin.assert(mul_u32(u32_max, 2) == u32_max.wrapping_mul(2))

    // 64-bit
    let i64_max: i64 = 9223372036854775807
    let i64_min: i64 = -9223372036854775807 - 1
    let u64_zero: u64 = 0
    let u64_one: u64 = 1
    let u64_hi: u64 = u64_one << 63
    let u64_max: u64 = (u64_hi - 1) + u64_hi
    builtin.assert(builtin.wrapping_add(i64_max, 1) == i64_min)
    builtin.assert(add_i64(i64_max, 1) == i64_max.wrapping_add(1))
    builtin.assert(builtin.wrapping_sub(u64_zero, 1) == u64_max)
    builtin.assert(sub_u64(u64_zero, 1) == u64_zero.wrapping_sub(1))
    builtin.assert(builtin.wrapping_mul(i64_max, 2) == -2)
    builtin.assert(mul_i64(i64_max, 2) == i64_max.wrapping_mul(2))
    builtin.assert(builtin.wrapping_mul(u64_max, 2) == u64_max - 1)
    builtin.assert(mul_u64(u64_max, 2) == u64_max.wrapping_mul(2))

    // 128-bit
    let i128_one: i128 = 1
    let i128_half: i128 = i128_one << 126
    let i128_max: i128 = (i128_half - 1) + i128_half
    let i128_min: i128 = -i128_max - 1
    let u128_zero: u128 = 0
    let u128_one: u128 = 1
    let u128_hi: u128 = u128_one << 127
    let u128_max: u128 = (u128_hi - 1) + u128_hi
    builtin.assert(builtin.wrapping_add(i128_max, 1) == i128_min)
    builtin.assert(builtin.wrapping_add(i128_min, -1) == i128_max)
    builtin.assert(add_i128(i128_max, 1) == i128_max.wrapping_add(1))
    builtin.assert(builtin.wrapping_sub(u128_zero, 1) == u128_max)
    builtin.assert(sub_u128(u128_zero, 1) == u128_zero.wrapping_sub(1))
    builtin.assert(builtin.wrapping_mul(i128_max, 2) == -2)
    builtin.assert(mul_i128(i128_max, 2) == i128_max.wrapping_mul(2))
    builtin.assert(builtin.wrapping_mul(u128_max, 2) == u128_max - 1)
    builtin.assert(mul_u128(u128_max, 2) == u128_max.wrapping_mul(2))
    let u128_low64_max: u128 = (u128_one << 64) - 1
    builtin.assert(builtin.wrapping_add(u128_zero, 0xFFFFFFFFFFFFFFFF) == u128_low64_max)
    builtin.assert(builtin.wrapping_add(u128_zero, 0xFFFFFFFFFFFFFFFF) == u128_zero.wrapping_add(0xFFFFFFFFFFFFFFFF))
    builtin.assert(builtin.wrapping_add(u128_zero, 0x9e3779b97f4a7c15) == u128_zero.wrapping_add(0x9e3779b97f4a7c15))
}
"""

SIDE_EFFECT_SRC = """\
package test_r35_side_effects

import std.collections.{Vec}

fn push_u8(mut log: Vec[i64], tag: i64, value: u8) -> u8 {
    log.push(tag)
    return value
}

fn push_i16(mut log: Vec[i64], tag: i64, value: i16) -> i16 {
    log.push(tag)
    return value
}

fn main() -> void {
    let mut log: Vec[i64] = Vec[i64].new()
    let r1 = builtin.wrapping_add(push_u8(mut log, 10, 255), push_u8(mut log, 20, 2))
    let r2 = builtin.wrapping_sub(push_u8(mut log, 30, 0), push_u8(mut log, 40, 1))
    let r3 = builtin.wrapping_mul(push_i16(mut log, 50, 32767), push_i16(mut log, 60, 2))
    builtin.assert(r1 == 1)
    builtin.assert(r2 == 255)
    builtin.assert(r3 == -2)
    builtin.assert(log.len() == 6)
    builtin.assert(log.index_get(0) == 10)
    builtin.assert(log.index_get(1) == 20)
    builtin.assert(log.index_get(2) == 30)
    builtin.assert(log.index_get(3) == 40)
    builtin.assert(log.index_get(4) == 50)
    builtin.assert(log.index_get(5) == 60)
}
"""

CBPIR_INSPECT_SRC = """\
package test_r35_cbpir

pub fn w_add_i8_const(x: i8) -> i8 { return builtin.wrapping_add(x, 1) }
pub fn w_sub_u8_const(x: u8) -> u8 { return builtin.wrapping_sub(x, 1) }
pub fn w_mul_i8_dyn(x: i8, y: i8) -> i8 { return builtin.wrapping_mul(x, y) }
pub fn w_add_i16_const(x: i16) -> i16 { return builtin.wrapping_add(x, 1) }
pub fn w_sub_u16_const(x: u16) -> u16 { return builtin.wrapping_sub(x, 1) }
pub fn w_mul_i32_const(x: i32) -> i32 { return builtin.wrapping_mul(x, 2) }
pub fn w_add_i32_neg_const(x: i32) -> i32 { return builtin.wrapping_add(x, -1) }
pub fn w_add_u32_dyn(x: u32, y: u32) -> u32 { return builtin.wrapping_add(x, y) }
pub fn w_add_i64_const(x: i64) -> i64 { return builtin.wrapping_add(x, 1) }
pub fn w_sub_u64_const(x: u64) -> u64 { return builtin.wrapping_sub(x, 1) }
pub fn w_mul_i128_const(x: i128) -> i128 { return builtin.wrapping_mul(x, 2) }
pub fn w_add_i128_neg_const(x: i128) -> i128 { return builtin.wrapping_add(x, -1) }
pub fn w_sub_u128_const(x: u128) -> u128 { return builtin.wrapping_sub(x, 1) }
pub fn w_add_u128_hi64_const(x: u128) -> u128 { return builtin.wrapping_add(x, 0xFFFFFFFFFFFFFFFF) }

pub fn regular_add_i8(x: i8, y: i8) -> i8 { return x + y }
pub fn regular_sub_u8(x: u8, y: u8) -> u8 { return x - y }
pub fn regular_mul_i8(x: i8, y: i8) -> i8 { return x * y }
"""


class TestR35WrappingBuiltin(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova_bin = _resolve_kova_bin()
        if not cls.kova_bin.is_file():
            raise RuntimeError(f"KOVA_BIN not found: {cls.kova_bin}")

    def _build_and_run(self, src: str, name: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix=f".r35_{name}_", dir=REPO_ROOT) as td:
            td_path = Path(td)
            src_path = td_path / f"{name}.kova"
            exe_path = td_path / (f"{name}.exe" if os.name == "nt" else name)
            src_path.write_text(src, encoding="utf-8")
            build = _run([str(self.kova_bin), "build", str(src_path), "-o", str(exe_path)])
            self.assertEqual(
                build.returncode,
                0,
                f"build failed for {name}:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
            )
            return _run([str(exe_path)])

    def test_runtime_all_widths_constants_dynamic_parity(self) -> None:
        res = self._build_and_run(RUNTIME_PARITY_SRC, "wrapping_parity")
        self.assertEqual(
            res.returncode,
            0,
            f"runtime parity failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )

    def test_runtime_side_effecting_operands(self) -> None:
        res = self._build_and_run(SIDE_EFFECT_SRC, "wrapping_side_effects")
        self.assertEqual(
            res.returncode,
            0,
            f"side-effect test failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )

    def test_regular_arithmetic_still_traps(self) -> None:
        cases = [
            (
                "checked_add_trap",
                """\
package trap_add
fn add_checked(a: i8, b: i8) -> i8 { return a + b }
fn main() -> void {
    let r = add_checked(127, 1)
    builtin.assert(r == -128)
}
""",
            ),
            (
                "checked_sub_trap",
                """\
package trap_sub
fn sub_checked(a: u8, b: u8) -> u8 { return a - b }
fn main() -> void {
    let r = sub_checked(0, 1)
    builtin.assert(r == 255)
}
""",
            ),
            (
                "checked_sub_signed_trap",
                """\
package trap_sub_signed
fn sub_checked(a: i8, b: i8) -> i8 { return a - b }
fn main() -> void {
    let r = sub_checked(-128, 1)
    builtin.assert(r == 127)
}
""",
            ),
            (
                "checked_mul_trap",
                """\
package trap_mul
fn mul_checked(a: u8, b: u8) -> u8 { return a * b }
fn main() -> void {
    let r = mul_checked(200, 2)
    builtin.assert(r == 144)
}
""",
            ),
            (
                "checked_mul_signed_trap",
                """\
package trap_mul_signed
fn mul_checked(a: i8, b: i8) -> i8 { return a * b }
fn main() -> void {
    let r = mul_checked(100, 2)
    builtin.assert(r == -56)
}
""",
            ),
        ]
        for case_name, src in cases:
            with self.subTest(case=case_name):
                res = self._build_and_run(src, case_name)
                self.assertNotEqual(
                    res.returncode,
                    0,
                    f"expected {case_name} to trap with non-zero exit code",
                )
                self.assertIn(
                    "arithmetic overflow",
                    res.stderr,
                    f"expected {case_name} stderr to report arithmetic overflow, got:\n{res.stderr}",
                )

    def test_cbpir_emits_wrapping_intop_and_compatible_widths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r35_cbpir_") as td:
            td_path = Path(td)
            src_path = td_path / "wrapping_cbpir.kova"
            cbpir_path = td_path / "wrapping.cbpir"
            src_path.write_text(CBPIR_INSPECT_SRC, encoding="utf-8")

            chk = _run(
                [str(self.kova_bin), "check", str(src_path), "--emit-cbpir", str(cbpir_path)]
            )
            self.assertEqual(
                chk.returncode,
                0,
                f"check --emit-cbpir failed:\nstdout:\n{chk.stdout}\nstderr:\n{chk.stderr}",
            )
            parsed = _parse_cbpir(cbpir_path.read_bytes())

        type_kinds = parsed["type_kinds"]
        spans = parsed["spans"]
        funcs = parsed["funcs"]

        wrapping_specs = [
            ("w_add_i8_const", CBPIR_INTOP_WRAPPING_ADD, CBPIR_TY_I8, False, True),
            ("w_sub_u8_const", CBPIR_INTOP_WRAPPING_SUB, CBPIR_TY_U8, True, True),
            ("w_mul_i8_dyn", CBPIR_INTOP_WRAPPING_MUL, CBPIR_TY_I8, False, False),
            ("w_add_i16_const", CBPIR_INTOP_WRAPPING_ADD, CBPIR_TY_I16, False, True),
            ("w_sub_u16_const", CBPIR_INTOP_WRAPPING_SUB, CBPIR_TY_U16, True, True),
            ("w_mul_i32_const", CBPIR_INTOP_WRAPPING_MUL, CBPIR_TY_I32, False, True),
            ("w_add_i32_neg_const", CBPIR_INTOP_WRAPPING_ADD, CBPIR_TY_I32, False, True),
            ("w_add_u32_dyn", CBPIR_INTOP_WRAPPING_ADD, CBPIR_TY_U32, True, False),
            ("w_add_i64_const", CBPIR_INTOP_WRAPPING_ADD, CBPIR_TY_I64, False, True),
            ("w_sub_u64_const", CBPIR_INTOP_WRAPPING_SUB, CBPIR_TY_U64, True, True),
            ("w_mul_i128_const", CBPIR_INTOP_WRAPPING_MUL, CBPIR_TY_I128, False, True),
            ("w_add_i128_neg_const", CBPIR_INTOP_WRAPPING_ADD, CBPIR_TY_I128, False, True),
            ("w_sub_u128_const", CBPIR_INTOP_WRAPPING_SUB, CBPIR_TY_U128, True, True),
            ("w_add_u128_hi64_const", CBPIR_INTOP_WRAPPING_ADD, CBPIR_TY_U128, True, True),
        ]

        for fn_name, expected_kind, expected_ty_kind, expected_uns, is_const_rhs in wrapping_specs:
            with self.subTest(func=fn_name):
                fn = _find_func(funcs, fn_name)
                insts = fn["insts"]
                val_types = {
                    ins["result_id"]: ins["type_id"]
                    for ins in insts
                    if ins["result_id"] != CBPIR_NONE
                }

                plain_arith = [
                    ins
                    for ins in insts
                    if ins["opcode"] in (CBPIR_OP_ADD, CBPIR_OP_SUB, CBPIR_OP_MUL)
                ]
                self.assertEqual(
                    plain_arith,
                    [],
                    f"{fn_name} should not lower wrapping builtin to plain ADD/SUB/MUL",
                )

                if is_const_rhs and expected_ty_kind != CBPIR_TY_I64:
                    i64_const_or_cast = [
                        ins
                        for ins in insts
                        if (
                            ins["opcode"] == CBPIR_OP_CONST
                            and type_kinds[ins["type_id"]] == CBPIR_TY_I64
                        )
                        or ins["opcode"] in (CBPIR_OP_CAST, CBPIR_OP_NEG)
                    ]
                    self.assertEqual(
                        i64_const_or_cast,
                        [],
                        f"{fn_name} must emit target-typed CONST directly without i64 CONST/CAST/NEG intermediates",
                    )

                intops = [ins for ins in insts if ins["opcode"] == CBPIR_OP_INTOP]
                self.assertEqual(
                    len(intops),
                    1,
                    f"{fn_name} expected 1 CBPIR_OP_INTOP, got {len(intops)}",
                )
                ins = intops[0]
                self.assertEqual(ins["op2"], expected_kind)
                self.assertEqual(
                    ins["flags"] & (CBPIR_IF_NUW | CBPIR_IF_NSW),
                    0,
                    f"{fn_name} must not set NUW/NSW flags",
                )
                self.assertEqual(bool(ins["flags"] & CBPIR_IF_UNSIGNED), expected_uns)
                self.assertEqual(type_kinds[ins["type_id"]], expected_ty_kind)
                self.assertNotEqual(
                    ins["span_id"],
                    CBPIR_NONE,
                    f"{fn_name} must not have missing CBPIR_NONE span_id",
                )
                self.assertLess(
                    ins["span_id"],
                    fn["spans_len"],
                    f"{fn_name} span_id {ins['span_id']} out of pod spans range {fn['spans_len']}",
                )
                span_entry = spans[fn["spans_start"] + ins["span_id"]]
                self.assertGreater(
                    span_entry["line"],
                    0,
                    f"{fn_name} must preserve non-zero source line in SpanScopeTab",
                )

                # Verify both operands were reconciled to the same type as the INTOP result.
                if ins["op0"] in val_types:
                    self.assertEqual(val_types[ins["op0"]], ins["type_id"])
                if ins["op1"] in val_types:
                    self.assertEqual(val_types[ins["op1"]], ins["type_id"])

        regular_specs = [
            ("regular_add_i8", CBPIR_OP_ADD),
            ("regular_sub_u8", CBPIR_OP_SUB),
            ("regular_mul_i8", CBPIR_OP_MUL),
        ]
        for fn_name, expected_op in regular_specs:
            with self.subTest(func=fn_name):
                fn = _find_func(funcs, fn_name)
                insts = fn["insts"]
                self.assertTrue(
                    any(ins["opcode"] == expected_op for ins in insts),
                    f"{fn_name} expected plain checked opcode {expected_op}",
                )
                self.assertFalse(
                    any(ins["opcode"] == CBPIR_OP_INTOP for ins in insts),
                    f"{fn_name} should not emit CBPIR_OP_INTOP",
                )


if __name__ == "__main__":
    unittest.main()
