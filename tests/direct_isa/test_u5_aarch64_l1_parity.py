#!/usr/bin/env python3
"""Track U5 verification suite: AArch64 Direct Native -> canonical packages/kova_isa L1 migration.

Validates:
  1. Static single-source-of-truth: `arm64_isa.kova` delegates 100% of instruction
     bitfield encoding and branch fixup arithmetic to `x.isa` L1 with zero duplicate
     bitfield shifts, zero hand-rolled opcode builders, and zero L2/L3 imports.
     `arm64_hotpatch.kova` and `arm64_lower_ops.kova` likewise have zero redundant raw
     instruction words where L1 encoders already exist.
  2. Boundary & parity audits: `audit_isa_boundaries.py`, `audit_stage1_boundaries.py`,
     `check_isa_parity.py`, and `export_kova_isa.py --out <tmp> --verify`.
  3. Direct AArch64 Mach-O (execution + LLVM stdout parity) and ELF64 (`ET_REL`,
     `EM_AARCH64`) cross-target emission across arithmetic/i128, FP/callee-saves,
     sret/branches/match, large stack frame probes (>=4096B), and rodata/indirect calls.
"""
from __future__ import annotations

import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ARM64_ISA = REPO_ROOT / "compiler/direct_aarch64/arm64_isa.kova"
ARM64_HOTPATCH = REPO_ROOT / "compiler/direct_aarch64/arm64_hotpatch.kova"
ARM64_LOWER_OPS = REPO_ROOT / "compiler/direct_aarch64/arm64_lower_ops.kova"


def find_kova() -> Path:
    for cand in (
        os.environ.get("KOVA"),
        "/tmp/bld-053-u5/kova",
        "/tmp/bld-053-u5/self-hosted-bin/kova",
        "/tmp/bld-053-u5/stage1-bin/kova",
        str(REPO_ROOT / "build/kova"),
    ):
        if cand and Path(cand).is_file():
            return Path(cand)
    raise RuntimeError("No built kova binary found (set KOVA=...)")


def find_backend_rsp(kova: Path) -> str | None:
    if os.environ.get("KOVA_BACKEND_RSP"):
        return os.environ["KOVA_BACKEND_RSP"]
    rsp = kova.resolve().parent / "keel_backend_libs.rsp"
    if rsp.is_file():
        return str(rsp)
    rsp_root = kova.resolve().parent.parent / "keel_backend_libs.rsp"
    if rsp_root.is_file():
        return str(rsp_root)
    return None


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def make_env(kova: Path, cache_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["KOVA_SOURCE_ROOT"] = str(REPO_ROOT)
    env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
    rsp = find_backend_rsp(kova)
    if rsp:
        env["KOVA_BACKEND_RSP"] = rsp
    return env


FIXTURES: dict[str, str] = {
    "arith_bitops_i128": """
fn add_sub_mul_div(a: i64, b: i64, c: i32) -> i64 {
    let x = (a + b) * (a - b)
    let y = if b != 0 { a / b + a % b } else { 0 }
    let z = ((a << 3) | (b >> 2)) ^ (~a & 0x7f)
    let w = (c as i64) + ((c & 0xff) as i64) + ((c >> 4) as i64)
    return x + y + z + w
}

fn bitmanip_shifts(n: u64, k: u32) -> u64 {
    let r = (n << 7) | (n >> 57)
    let s = (n >> ((k & 31) as u64)) ^ (n << ((k & 15) as u64))
    let m = (n & 0x0f0f0f0f0f0f0f0f) | ((n ^ 0x55aa) << 1)
    return (r ^ s) ^ m
}

fn i128_math(a: i128, b: i128) -> i64 {
    let s = a + b
    let d = a - b
    let p = a * b
    return ((s ^ d) + (p & (0xffffffff as i128))) as i64
}

fn main() {
    let v1 = add_sub_mul_div(12345, 67, -19)
    let v2 = bitmanip_shifts(0x0eadbeefcafebabe, 5)
    let v3 = i128_math(1000000 as i128, 98765 as i128)
    print_i64(v1)
    print_i64(v2 as i64)
    print_i64(v3)
}
""",
    "fp_and_callee_saves": """
fn fp_kernel(a: f64, b: f64, c: f32, d: f32) -> f64 {
    let x1 = a + b
    let x2 = a - b
    let x3 = x1 * x2
    let x4 = if b != 0.0 { x3 / b } else { -x3 }
    let s1 = (c + d) * (c - d)
    let s2 = s1 as f64
    return x4 + s2
}

fn leaf_mix(a: i64, b: i64, c: i64, d: i64, e: i64, f: i64, g: i64, h: i64) -> i64 {
    return a + b * 2 + c * 3 + d * 5 + e * 7 + f * 11 + g * 13 + h * 17
}

fn pressure_callee_saves(n: i64) -> i64 {
    let a = n + 1
    let b = n + 2
    let c = n + 3
    let d = n + 4
    let e = n + 5
    let f = n + 6
    let g = n + 7
    let h = n + 8
    let fa = (n as f64) + 1.5
    let fb = (n as f64) + 2.5
    let fc = (n as f64) + 3.5
    let fd = (n as f64) + 4.5
    let m1 = leaf_mix(a, b, c, d, e, f, g, h)
    let m2 = fp_kernel(fa, fb, fc as f32, fd as f32)
    let m3 = leaf_mix(h, g, f, e, d, c, b, a)
    return m1 + m3 + (m2 as i64) + a + b + c + d + e + f + g + h + ((fa + fb + fc + fd) as i64)
}

fn main() {
    print_i64(pressure_callee_saves(17))
}
""",
    "calls_sret_branches_loops": """
struct BigAgg { a: i64, b: i64, c: i64, d: i64, e: i64, f: i64 }

fn make_big(x: i64) -> BigAgg {
    return BigAgg { a: x + 1, b: x + 2, c: x + 3, d: x + 4, e: x + 5, f: x + 6 }
}

fn sum_big(v: BigAgg) -> i64 {
    return v.a + v.b + v.c + v.d + v.e + v.f
}

fn branch_loop(n: i64) -> i64 {
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < n {
        if (i & 3) == 0 { acc += i * 3 }
        else if (i & 3) == 1 { acc -= i }
        else if (i & 3) == 2 { acc ^= i << 2 }
        else { acc += 7 }
        i += 1
    }
    return acc
}

fn match_switch(k: i64) -> i64 {
    return match k {
        0 => 101, 1 => 202, 2 => 303, 3 => 404, 4 => 505, _ => k * 13 + 7,
    }
}

fn main() {
    let b = make_big(10)
    let s = sum_big(b)
    let l = branch_loop(64)
    let mut m: i64 = 0
    for i in 0..8 { m += match_switch(i) }
    print_i64(s)
    print_i64(l)
    print_i64(m)
}
""",
    "large_stack_frame_and_mem": """
fn stack_probe_heavy(x: i64) -> i64 {
    let mut arr: [i64; 600] = [0; 600]
    let mut i: i64 = 0
    while i < 600 { arr[i] = x + i * 3; i += 1 }
    let mut sum: i64 = 0
    i = 0
    while i < 600 { sum += arr[i]; i += 7 }
    return sum
}

fn byte_half_ops(seed: i64) -> i64 {
    let mut buf: [u8; 32] = [0; 32]
    let mut i: i64 = 0
    while i < 32 { buf[i] = ((seed + i * 11) & 0xff) as u8; i += 1 }
    let mut acc: i64 = 0
    i = 0
    while i < 32 { acc += buf[i] as i64; i += 1 }
    return acc
}

fn main() {
    print_i64(stack_probe_heavy(5))
    print_i64(byte_half_ops(13))
}
""",
    "rodata_and_indirect": """
fn apply_op(op: fn(i64, i64) -> i64, a: i64, b: i64) -> i64 { return op(a, b) }
fn op_add(a: i64, b: i64) -> i64 { return a + b }
fn op_mul(a: i64, b: i64) -> i64 { return a * b }

fn main() {
    println("baseline rodata string alpha")
    println("baseline rodata string beta")
    print_i64(apply_op(op_add, 19, 23) + apply_op(op_mul, 6, 7))
}
""",
}


class TestU5AArch64L1Parity(unittest.TestCase):
    def test_01_arm64_isa_delegates_strictly_to_l1(self) -> None:
        raw = ARM64_ISA.read_text(encoding="utf-8")
        code = strip_comments(raw)
        self.assertIn("import x.isa.{", code)
        for required in (
            "a64_enc_add", "a64_enc_sub", "a64_enc_stp_pre", "a64_enc_ldp_post",
            "a64_enc_stp_d_pre", "a64_enc_ldp_d_post", "a64_enc_mov_imm64_plan",
            "a64_enc_rbit_32", "a64_enc_clz_64", "a64_enc_umulh", "a64_enc_smulh",
            "a64_enc_fadd", "a64_enc_fmov_gp_to_fp", "a64_pair_off_valid",
            "fixup_a64_b26", "fixup_a64_b19",
        ):
            self.assertIn(required, code, f"missing L1 delegation symbol: {required}")

        # Zero L2/L3 imports or symbols allowed in compiler/direct_aarch64/.
        for forbidden_layer in ("CodeBuffer", "ExecArena", "ExecSlab", "RelocLinker", "PublishedCodeLease"):
            self.assertNotIn(forbidden_layer, code, f"forbidden L2/L3 symbol in arm64_isa.kova: {forbidden_layer}")
        self.assertIsNone(re.search(r"\bVec\s*\[", code), "forbidden heap Vec[ in arm64_isa.kova")

        # Zero duplicate instruction bitfield encoding shifts or opcode builders.
        for pat in (
            r"\.code\(\)\s*<<\s*(?:5|10|16)",
            r"imm7\s*<<\s*15",
            r"imm12\s*<<\s*10",
            r"imm9\s*<<\s*12",
            r"0x91000000", r"0x11000000", r"0x51000000", r"0xd10003ff",
            r"0x14000000", r"0x94000000", r"0x54000000", r"0x54000040",
            r"0x34000000", r"0x35000000", r"0x90000000", r"0xd503201f",
            r"0xd65f03c0", r"0xd4200000", r"0xd63f0000", r"0xf9400000",
            r"0xf9000000", r"0xa9800000", r"0xa8c00000", r"0xa9000000",
            r"0xa9400000", r"0x6d800000", r"0x6cc00000", r"0x6d000000",
            r"0x6d400000", r"0x5ac00000", r"0xdac00000", r"0x5ac01000",
            r"0xdac01000", r"0xf1000610",
        ):
            self.assertIsNone(re.search(pat, code), f"duplicate bitfield encoding pattern left in arm64_isa.kova: {pat}")

        # Strictly smaller than pre-migration 1440-line baseline.
        self.assertLess(len(raw.splitlines()), 1440)

        # Hotpatch stubs and lower_ops overflow ops also delegate to L1.
        hp = strip_comments(ARM64_HOTPATCH.read_text(encoding="utf-8"))
        self.assertIn("a64_enc_adrp_placeholder", hp)
        self.assertIn("a64_enc_ldr_scaled", hp)
        self.assertIn("a64_enc_br", hp)
        for raw_word in ("0x90000010", "0xf9400210", "0xd61f0200"):
            self.assertNotIn(raw_word, hp)

        lo = strip_comments(ARM64_LOWER_OPS.read_text(encoding="utf-8"))
        for raw_word in ("0x9b417c03", "0x9bc17c03", "0xeb010002", "0xab010002"):
            self.assertNotIn(raw_word, lo)

    def test_02_boundary_parity_and_export_audits(self) -> None:
        kova = find_kova()
        rsp = find_backend_rsp(kova)
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(REPO_ROOT)
        env["KOVA"] = str(kova)
        if rsp:
            env["KOVA_BACKEND_RSP"] = rsp

        for cmd in (
            [sys.executable, "-B", "scripts/audit_isa_boundaries.py"],
            [sys.executable, "-B", "scripts/audit_stage1_boundaries.py"],
            [sys.executable, "-B", "scripts/check_isa_parity.py", "--kova", str(kova)],
        ):
            p = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, f"{cmd} failed:\n{p.stdout}\n{p.stderr}")

        with tempfile.TemporaryDirectory(prefix="u5-export-") as td:
            out_dir = Path(td) / "kova-isa-export"
            cmd = [
                sys.executable, "-B", "scripts/export_kova_isa.py",
                "--out", str(out_dir), "--verify", "--kova", str(kova),
            ]
            if rsp:
                cmd.extend(["--backend-rsp", rsp])
            p = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, f"export verify failed:\n{p.stdout}\n{p.stderr}")

    def test_03_direct_aarch64_exec_and_elf64_parity(self) -> None:
        kova = find_kova()
        with tempfile.TemporaryDirectory(prefix="u5-exec-") as td:
            root = Path(td)
            for name, src_text in FIXTURES.items():
                src = root / f"{name}.kova"
                src.write_text(src_text.lstrip("\n"), encoding="utf-8")

                bin_dir = root / f"{name}_direct"
                bin_llvm = root / f"{name}_llvm"
                r_dir = subprocess.run(
                    [str(kova), "build", "--backend=direct-strict", "--opt=0", str(src), "-o", str(bin_dir)],
                    env=make_env(kova, root / f"c_dir_{name}"),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(r_dir.returncode, 0, f"direct build {name} failed:\n{r_dir.stdout}\n{r_dir.stderr}")

                r_llvm = subprocess.run(
                    [str(kova), "build", "--backend=llvm", "--opt=0", str(src), "-o", str(bin_llvm)],
                    env=make_env(kova, root / f"c_llvm_{name}"),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(r_llvm.returncode, 0, f"llvm build {name} failed:\n{r_llvm.stdout}\n{r_llvm.stderr}")

                out_dir = subprocess.run([str(bin_dir)], capture_output=True, text=True, timeout=30)
                out_llvm = subprocess.run([str(bin_llvm)], capture_output=True, text=True, timeout=30)
                self.assertEqual(out_dir.returncode, 0, f"{name} direct exited {out_dir.returncode}")
                self.assertEqual(out_llvm.returncode, 0, f"{name} llvm exited {out_llvm.returncode}")
                self.assertEqual(out_dir.stdout, out_llvm.stdout, f"stdout mismatch on {name}")

                # Cross-emit ELF64 (aarch64-unknown-linux-gnu)
                obj_elf = root / f"{name}_elf.o"
                c_elf = root / f"c_elf_{name}"
                r_elf = subprocess.run(
                    [str(kova), "build", "--backend=direct-strict", "--opt=0",
                     "--target=aarch64-unknown-linux-gnu", "--emit-obj", str(src), "-o", str(obj_elf)],
                    env=make_env(kova, c_elf),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(r_elf.returncode, 0, f"ELF64 build {name} failed:\n{r_elf.stdout}\n{r_elf.stderr}")
                elf_bytes = obj_elf.read_bytes()
                if elf_bytes[:4] != b"\x7fELF":
                    elfs = [p for p in c_elf.rglob("*.o") if p.read_bytes()[:4] == b"\x7fELF"]
                    self.assertTrue(elfs, f"no ELF64 objects emitted for {name}")
                    elf_bytes = elfs[0].read_bytes()
                self.assertEqual(elf_bytes[:4], b"\x7fELF")
                e_type, e_machine = struct.unpack_from("<HH", elf_bytes, 16)
                self.assertEqual(e_type, 1)      # ET_REL
                self.assertEqual(e_machine, 183) # EM_AARCH64


if __name__ == "__main__":
    unittest.main()
