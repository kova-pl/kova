"""E2E & Cross-Target Verification for 0.5.2 Audit Lane 4 (`052-s-direct-native`).

Covers all 4 Direct Native correctness items:
- B-S1 (ARM64): coroutine resume functions preserve checked arithmetic traps (+ - * / % << >>).
- B-S3 (x86-64): 24B String/Bytes equality calls `keel_str_value_eq`; shifts emit bounds checks
  (`cmp` + `jb` + `ud2`); signed unary negation emits overflow check (`neg` + `jno` + `ud2`).
- B-S4 (x86-64 & ARM64): x86-64 `@export` rejects incompatible FCA-vs-C-ABI aggregate signatures
  via `DirectError.Fallback` while keeping pure scalar exports on Direct Native; ARM64 C interop
  never straddles an 8B-aligned 16B or 12B composite across `X7` + stack.
- B-S6 (x86-64 & ARM64): SysV x86-64 aligns `RSP` by 8 before `mov rbp, rsp` when saving an even
  number of GPRs (with valid DWARF `.eh_frame`); ARM64 large frames (`>= 4096B`) emit a
  page-by-page `str xzr, [sp]` stack-probe loop and run correctly across all pages.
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


ROOT = Path(__file__).resolve().parents[3]

LLVM_SEARCH_PATHS = os.pathsep.join(
    [
        "/opt/homebrew/opt/llvm@23/bin",
        "/opt/homebrew/opt/llvm/bin",
        "/usr/local/opt/llvm/bin",
        "/usr/bin",
        "/usr/local/bin",
    ]
)


def resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN", "")
    if env_bin:
        return Path(env_bin).resolve()
    for cand in (
        Path("/tmp/bld-052-direct-native/kova"),
        ROOT / "build" / "kova",
    ):
        if cand.exists():
            return cand.resolve()
    raise FileNotFoundError("Set KOVA_BIN or build kova first")


def resolve_rt_lib(kova_bin: Path) -> str:
    for key in ("KOVA_RT_LIB", "KEEL_RT_LIB"):
        env_rt = os.environ.get(key, "")
        if env_rt and Path(env_rt).exists():
            return str(Path(env_rt).resolve())
    for cand in (
        kova_bin.parent / "libkova_rt.a",
        ROOT / "build" / "libkova_rt.a",
    ):
        if cand.exists():
            return str(cand.resolve())
    return ""


def find_tool(name: str) -> str | None:
    return shutil.which(name) or shutil.which(name, path=LLVM_SEARCH_PATHS)


def is_darwin_arm64() -> bool:
    return platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64")


def base_env(kova_bin: Path, cache_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("KOVA_DEBUG_BACKEND", None)
    env.update(
        {
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_GLOBAL_CACHE_DIR": str(cache_dir),
            "KEEL_GLOBAL_CACHE_DIR": str(cache_dir),
            "KOVA_LOCAL_CACHE_DIR": str(cache_dir / "local"),
            "KEEL_LOCAL_CACHE_DIR": str(cache_dir / "local"),
            "KOVA_DIRECT_TRACE": "1",
        }
    )
    rt = resolve_rt_lib(kova_bin)
    if rt:
        env["KOVA_RT_LIB"] = rt
        env["KEEL_RT_LIB"] = rt
    if extra:
        env.update(extra)
    return env


def run_cmd(args: list[str], env: dict[str, str] | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, env=env, text=True, capture_output=True, timeout=timeout)


class TestAuditDirectNativeE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.rt_lib = resolve_rt_lib(cls.kova)
        cls.objdump = find_tool("llvm-objdump")
        cls.dwarfdump = find_tool("llvm-dwarfdump")
        cls.cc = find_tool("clang") or find_tool("cc")

    @unittest.skipUnless(is_darwin_arm64(), "requires native macOS ARM64 host")
    def test_bs1_arm64_coro_checked_arithmetic_and_parity(self) -> None:
        # Use a real stackless coroutine (`keel_coro_yield`) so pir_coro_split generates
        # a raw-SSA `$sl_resume` function using PARAM/BLOCK/JUMP/PHI on ARM64 Direct Native.
        simple_coro = """package main

extern "C" fn keel_coro_yield()

fn step(op: i64, a: i64, b: i64) -> i64 {
    unsafe { keel_coro_yield() }
    if op == 1 { return a + b }
    if op == 2 { return a - b }
    if op == 3 { return a * b }
    if op == 4 { return a / b }
    if op == 5 { return a % b }
    if op == 6 { return a << b }
    if op == 7 { return a >> b }
    return 0
}
"""
        cases = [
            ("ok_add", "step(1, 20, 22)", True, "42\n"),
            ("ovf_add", "step(1, 9223372036854775807, 1)", False, ""),
            ("ovf_sub", "step(2, -9223372036854775807 - 1, 1)", False, ""),
            ("ovf_mul", "step(3, 9223372036854775807, 2)", False, ""),
            ("div_zero", "step(4, 10, 0)", False, ""),
            ("rem_zero", "step(5, 10, 0)", False, ""),
            ("shl_oob", "step(6, 1, 64)", False, ""),
            ("shr_neg", "step(7, 8, -1)", False, ""),
        ]
        with tempfile.TemporaryDirectory(prefix="kova-bs1-") as td:
            root = Path(td)
            cache_d = root / "cache_d"
            cache_l = root / "cache_l"
            for name, expr, ok, expected in cases:
                with self.subTest(case=name):
                    src = root / f"{name}.kova"
                    src.write_text(simple_coro + f"\nfn main() {{ print_i64({expr}) }}\n")
                    exe_d = root / f"{name}_d"
                    exe_l = root / f"{name}_l"
                    bd = run_cmd([str(self.kova), "build", "--backend=direct-strict", "--opt=0", str(src), "-o", str(exe_d), "--global-cache-dir", str(cache_d)], env=base_env(self.kova, cache_d))
                    self.assertEqual(bd.returncode, 0, f"direct-strict build {name} failed:\n{bd.stdout}\n{bd.stderr}")
                    self.assertIn("backend=direct-aarch64", bd.stderr)
                    rd = run_cmd([str(exe_d)])
                    if ok:
                        self.assertEqual(rd.returncode, 0, rd.stderr)
                        self.assertEqual(rd.stdout, expected)
                        bl = run_cmd([str(self.kova), "build", "--backend=llvm", "--opt=0", str(src), "-o", str(exe_l), "--global-cache-dir", str(cache_l)], env=base_env(self.kova, cache_l))
                        self.assertEqual(bl.returncode, 0, f"llvm build {name} failed:\n{bl.stdout}\n{bl.stderr}")
                        rl = run_cmd([str(exe_l)])
                        self.assertEqual(rl.returncode, 0, rl.stderr)
                        self.assertEqual(rl.stdout, expected)
                    else:
                        self.assertNotEqual(rd.returncode, 0, f"direct {name} unexpectedly succeeded with {rd.stdout!r}")

    def test_bs3_x64_text_eq_shift_and_neg_codegen(self) -> None:
        self.assertIsNotNone(self.objdump, "llvm-objdump required")
        src_text = """package main

pub fn text_eq(a: String, b: String) -> bool {
    return a == b
}

pub fn text_ne(a: String, b: String) -> bool {
    return a != b
}

pub fn shl_checked(x: i64, n: i64) -> i64 {
    return x << n
}

pub fn shr_checked(x: i64, n: i64) -> i64 {
    return x >> n
}

pub fn neg_checked_i64(x: i64) -> i64 {
    return -x
}

pub fn neg_checked_i32(x: i32) -> i32 {
    return -x
}

fn main() -> i64 {
    return shl_checked(1, 3)
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-bs3-x64-") as td:
            root = Path(td)
            src = root / "bs3.kova"
            src.write_text(src_text)
            obj = root / "bs3.o"
            cache = root / "cache"
            res = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct", "--opt=0",
                    "--emit-obj", "--target=x86_64-unknown-linux-gnu",
                    str(src), "-o", str(obj), "--global-cache-dir", str(cache),
                ],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(res.returncode, 0, f"x64 direct emit-obj failed:\n{res.stdout}\n{res.stderr}")
            self.assertIn("pkg=main backend=direct-x86_64", res.stderr)

            # In multi-package emit-obj, locate the main package's direct-x86_64 object.
            dis_obj = obj
            for cand in sorted((cache / "m22-obj").rglob("*.o")):
                d = run_cmd([self.objdump, "-t", str(cand)])
                if "text_eq" in d.stdout and "shl_checked" in d.stdout:
                    dis_obj = cand
                    break

            dis = run_cmd([self.objdump, "-d", "-r", str(dis_obj)])
            self.assertEqual(dis.returncode, 0, dis.stdout + dis.stderr)
            text = dis.stdout

            # Split disassembly by function symbol headers.
            sections: dict[str, str] = {}
            cur_name = ""
            buf: list[str] = []
            for line in text.splitlines():
                m = re.match(r"^[0-9a-f]+\s+<([^>]+)>:$", line.strip())
                if m:
                    if cur_name:
                        sections[cur_name] = "\n".join(buf)
                    cur_name = m.group(1)
                    buf = []
                elif cur_name:
                    buf.append(line)
            if cur_name:
                sections[cur_name] = "\n".join(buf)

            def find_fn(suffix: str) -> str:
                for k, v in sections.items():
                    if k.endswith(suffix):
                        return v
                self.fail(f"missing function *{suffix} in:\n{list(sections.keys())}")

            # 1. Text equality must compare contents via keel_str_value_eq (directly or via String.eq).
            for fn in ("text_eq", "text_ne"):
                body = find_fn(fn)
                self.assertTrue(
                    "keel_str_value_eq" in body or "kova_fn_std_cmp__String.eq" in body,
                    f"{fn} missing text equality helper call:\n{body}",
                )

            # 2. Shifts must bounds-check against 64 and trap with ud2 before shl/sar.
            for fn in ("shl_checked", "shr_checked"):
                body = find_fn(fn)
                self.assertRegex(body, r"cmpq\s+\$0x40,", f"{fn} missing shift width cmpq $0x40:\n{body}")
                self.assertIn("jb", body, f"{fn} missing unsigned jb guard:\n{body}")
                self.assertIn("ud2", body, f"{fn} missing ud2 trap:\n{body}")

            # 3. Signed negation must trap on INT_MIN via jno + ud2.
            for fn in ("neg_checked_i64", "neg_checked_i32"):
                body = find_fn(fn)
                self.assertIn("neg", body, f"{fn} missing neg:\n{body}")
                self.assertIn("jno", body, f"{fn} missing jno overflow check:\n{body}")
                self.assertIn("ud2", body, f"{fn} missing ud2 trap:\n{body}")

    @unittest.skipUnless(is_darwin_arm64(), "requires native macOS ARM64 host")
    def test_bs3_arm64_distinct_string_eq_and_neg_trap(self) -> None:
        src_eq = """package main

fn main() {
    let a = "hello_" + "world"
    let b = "hel" + "lo_world"
    if a == b && !(a != b) {
        print_i64(1)
    } else {
        print_i64(0)
    }
}
"""
        src_neg = """package main

fn neg_i64(x: i64) -> i64 { return -x }

fn main() {
    let m: i64 = -9223372036854775807 - 1
    print_i64(neg_i64(m))
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-bs3-a64-") as td:
            root = Path(td)
            cache = root / "cache"
            s1 = root / "eq.kova"
            s1.write_text(src_eq)
            e1 = root / "eq"
            r1 = run_cmd([str(self.kova), "build", "--backend=direct", "--opt=0", str(s1), "-o", str(e1), "--global-cache-dir", str(cache)], env=base_env(self.kova, cache))
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            out1 = run_cmd([str(e1)])
            self.assertEqual(out1.returncode, 0, out1.stderr)
            self.assertEqual(out1.stdout, "1\n")

            s2 = root / "neg.kova"
            s2.write_text(src_neg)
            e2 = root / "neg"
            r2 = run_cmd([str(self.kova), "build", "--backend=direct", "--opt=0", str(s2), "-o", str(e2), "--global-cache-dir", str(cache)], env=base_env(self.kova, cache))
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            out2 = run_cmd([str(e2)])
            self.assertNotEqual(out2.returncode, 0, f"expected INT_MIN negation trap, got {out2.stdout!r}")

    def test_bs4_x64_export_abi_mismatch_falls_back(self) -> None:
        agg_export = """package main

pub struct PairI32 {
    pub a: i32,
    pub b: i32,
}

@export("c_take_pair")
pub fn take_pair(p: PairI32) -> i32 {
    return p.a + p.b
}

fn main() {}
"""
        scalar_export = """package main

@export("c_add_i64")
pub fn add_i64(a: i64, b: i64) -> i64 {
    return a + b
}

fn main() {}
"""
        with tempfile.TemporaryDirectory(prefix="kova-bs4-x64-") as td:
            root = Path(td)
            cache = root / "cache"
            s_agg = root / "agg.kova"
            s_agg.write_text(agg_export)
            o_agg = root / "agg.o"
            r_agg = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct-strict", "--opt=0",
                    "--emit-obj", "--target=x86_64-unknown-linux-gnu",
                    str(s_agg), "-o", str(o_agg), "--global-cache-dir", str(cache),
                ],
                env=base_env(self.kova, cache),
            )
            self.assertNotEqual(r_agg.returncode, 0, "direct-strict must reject incompatible PairI32 C export")
            self.assertIn("ABI wrapper", r_agg.stdout + r_agg.stderr)

            s_sc = root / "scalar.kova"
            s_sc.write_text(scalar_export)
            o_sc = root / "scalar.o"
            r_sc = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct-strict", "--opt=0",
                    "--emit-obj", "--target=x86_64-unknown-linux-gnu",
                    str(s_sc), "-o", str(o_sc), "--global-cache-dir", str(cache),
                ],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(r_sc.returncode, 0, f"scalar C export should succeed on direct-x86_64:\n{r_sc.stdout}\n{r_sc.stderr}")
            self.assertIn("backend=direct-x86_64", r_sc.stderr)

    @unittest.skipUnless(is_darwin_arm64(), "requires native macOS ARM64 host")
    def test_bs4_arm64_x7_composite_c_oracle_interop(self) -> None:
        self.assertIsNotNone(self.cc, "C compiler required")
        self.assertTrue(self.rt_lib, "libkova_rt.a required")
        c_src = """#include <stdint.h>
typedef struct { int64_t a; int64_t b; } S16;
typedef struct { int32_t x; int32_t y; int32_t z; } S12;
int64_t check_s16_at_x7(int64_t a0, int64_t a1, int64_t a2, int64_t a3,
                        int64_t a4, int64_t a5, int64_t a6, S16 s, int64_t tail) {
    return a0 + a1 + a2 + a3 + a4 + a5 + a6 + s.a * 10 + s.b * 100 + tail * 1000;
}
int64_t check_s12_at_x7(int64_t a0, int64_t a1, int64_t a2, int64_t a3,
                        int64_t a4, int64_t a5, int64_t a6, S12 s, int64_t tail) {
    return a0 + a1 + a2 + a3 + a4 + a5 + a6 + s.x * 10 + s.y * 100 + s.z * 1000 + tail * 10000;
}
"""
        kova_src = """package main

@repr(.c)
pub struct S16 {
    pub a: i64,
    pub b: i64,
}

@repr(.c)
pub struct S12 {
    pub x: i32,
    pub y: i32,
    pub z: i32,
}

extern "C" fn check_s16_at_x7(a0: i64, a1: i64, a2: i64, a3: i64,
                              a4: i64, a5: i64, a6: i64, s: S16, tail: i64) -> i64
extern "C" fn check_s12_at_x7(a0: i64, a1: i64, a2: i64, a3: i64,
                              a4: i64, a5: i64, a6: i64, s: S12, tail: i64) -> i64

fn main() {
    let r1 = unsafe { check_s16_at_x7(1, 2, 3, 4, 5, 6, 7, S16 { a: 8, b: 9 }, 2) }
    let r2 = unsafe { check_s12_at_x7(1, 2, 3, 4, 5, 6, 7, S12 { x: 2, y: 3, z: 4 }, 5) }
    print_i64(r1)
    print_i64(r2)
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-bs4-a64-") as td:
            root = Path(td)
            c_file = root / "oracle.c"
            c_obj = root / "oracle.o"
            c_file.write_text(c_src)
            cc_res = run_cmd([self.cc, "-c", str(c_file), "-o", str(c_obj)])
            self.assertEqual(cc_res.returncode, 0, cc_res.stderr)

            k_file = root / "main.kova"
            k_file.write_text(kova_src)
            exe = root / "main"
            cache = root / "cache"
            r = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct-strict", "--opt=0",
                    str(k_file), f"--link-lib={c_obj}", "-o", str(exe),
                    "--global-cache-dir", str(cache),
                ],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(r.returncode, 0, f"direct-strict X7 C interop failed:\n{r.stdout}\n{r.stderr}")
            run = run_cmd([str(exe)])
            self.assertEqual(run.returncode, 0, run.stderr)
            # 1+..+7 = 28; r1 = 28 + 80 + 900 + 2000 = 3008; r2 = 28 + 20 + 300 + 4000 + 50000 = 54348
            self.assertEqual(run.stdout, "3008\n54348\n")

    @unittest.skipUnless(is_darwin_arm64(), "requires native macOS ARM64 host")
    def test_bs4_arm64_v7_hfa_c_oracle_interop(self) -> None:
        self.assertIsNotNone(self.cc, "C compiler required")
        self.assertTrue(self.rt_lib, "libkova_rt.a required")
        c_src = """#include <stdint.h>
typedef struct { double x; double y; } Hfa2;
typedef struct { float a; float b; float c; } Hfa3f;
int64_t check_hfa2_at_v7(double d0, double d1, double d2, double d3,
                         double d4, double d5, double d6, Hfa2 h, double tail) {
    double sum = d0 + d1 + d2 + d3 + d4 + d5 + d6 + h.x * 10.0 + h.y * 100.0 + tail * 1000.0;
    return (int64_t)sum;
}
int64_t check_hfa3f_at_v6(float f0, float f1, float f2, float f3,
                          float f4, float f5, Hfa3f h, float tail) {
    double sum = f0 + f1 + f2 + f3 + f4 + f5 + h.a * 10.0 + h.b * 100.0 + h.c * 1000.0 + tail * 10000.0;
    return (int64_t)sum;
}
"""
        kova_src = """package main

@repr(.c)
pub struct Hfa2 {
    pub x: f64,
    pub y: f64,
}

@repr(.c)
pub struct Hfa3f {
    pub a: f32,
    pub b: f32,
    pub c: f32,
}

extern "C" fn check_hfa2_at_v7(d0: f64, d1: f64, d2: f64, d3: f64,
                               d4: f64, d5: f64, d6: f64, h: Hfa2, tail: f64) -> i64
extern "C" fn check_hfa3f_at_v6(f0: f32, f1: f32, f2: f32, f3: f32,
                                f4: f32, f5: f32, h: Hfa3f, tail: f32) -> i64

fn main() {
    let r1 = unsafe { check_hfa2_at_v7(1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, Hfa2 { x: 8.0, y: 9.0 }, 2.0) }
    let r2 = unsafe { check_hfa3f_at_v6(1.0, 2.0, 3.0, 4.0, 5.0, 6.0, Hfa3f { a: 2.0, b: 3.0, c: 4.0 }, 5.0) }
    print_i64(r1)
    print_i64(r2)
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-bs4-hfa-") as td:
            root = Path(td)
            c_file = root / "hfa_oracle.c"
            c_obj = root / "hfa_oracle.o"
            c_file.write_text(c_src)
            cc_res = run_cmd([self.cc, "-c", str(c_file), "-o", str(c_obj)])
            self.assertEqual(cc_res.returncode, 0, cc_res.stderr)

            k_file = root / "main.kova"
            k_file.write_text(kova_src)
            exe = root / "main"
            cache = root / "cache"
            r = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct-strict", "--opt=0",
                    str(k_file), f"--link-lib={c_obj}", "-o", str(exe),
                    "--global-cache-dir", str(cache),
                ],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(r.returncode, 0, f"direct-strict V7 HFA C interop failed:\n{r.stdout}\n{r.stderr}")
            run = run_cmd([str(exe)])
            self.assertEqual(run.returncode, 0, run.stderr)
            # r1 = 28 + 80 + 900 + 2000 = 3008; r2 = 21 + 20 + 300 + 4000 + 50000 = 54341
            self.assertEqual(run.stdout, "3008\n54341\n")

    def test_bs6_x64_sysv_eh_frame_and_alignment(self) -> None:
        self.assertIsNotNone(self.objdump, "llvm-objdump required")
        src_text = """package main

fn sink(v: i64) -> i64 {
    return v * 3 + 1
}

pub fn even_gpr_frame(x: i64, y: i64) -> i64 {
    let a = sink(x)
    let b = sink(y)
    return a + b + x + y
}

fn main() -> i64 {
    return even_gpr_frame(1, 10)
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-bs6-x64-") as td:
            root = Path(td)
            src = root / "bs6.kova"
            src.write_text(src_text)
            obj = root / "bs6.o"
            cache = root / "cache"
            r = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct-strict", "--opt=0",
                    "--emit-obj", "--target=x86_64-unknown-linux-gnu",
                    str(src), "-o", str(obj), "--global-cache-dir", str(cache),
                ],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            if self.dwarfdump:
                ver = run_cmd([self.dwarfdump, "--verify", str(obj)])
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("No errors.", ver.stdout)
                eh = run_cmd([self.dwarfdump, "--eh-frame", str(obj)])
                self.assertEqual(eh.returncode, 0, eh.stdout + eh.stderr)
                self.assertIn("CIE", eh.stdout)
                self.assertIn("FDE", eh.stdout)
            dis = run_cmd([self.objdump, "-d", str(obj)])
            self.assertEqual(dis.returncode, 0, dis.stdout + dis.stderr)
            # Every prologue with an even number of pushed GPRs must emit `subq $0x8, %rsp` before `movq %rsp, %rbp`.
            lines = dis.stdout.splitlines()
            for idx, ln in enumerate(lines):
                if "movq" in ln and "%rsp, %rbp" in ln:
                    # Count contiguous pushq instructions immediately preceding (allowing optional subq $0x8, %rsp).
                    j = idx - 1
                    has_sub8 = False
                    if j >= 0 and re.search(r"subq\s+\$0x8,\s+%rsp", lines[j]):
                        has_sub8 = True
                        j -= 1
                    pushes = 0
                    while j >= 0 and "pushq" in lines[j]:
                        pushes += 1
                        j -= 1
                    if pushes > 0 and (pushes % 2) == 0:
                        self.assertTrue(
                            has_sub8,
                            f"even push count ({pushes}) missing subq $0x8, %rsp before movq %rsp, %rbp:\n"
                            + "\n".join(lines[max(0, idx - 6): idx + 2]),
                        )

    @unittest.skipUnless(is_darwin_arm64(), "requires native macOS ARM64 host")
    def test_bs6_arm64_large_frame_stack_probe_live(self) -> None:
        src_text = """package main

fn touch_pages() -> i64 {
    let mut buf: [u8; 20480] = [0; 20480]
    buf[0] = 11
    buf[4095] = 12
    buf[4096] = 13
    buf[8191] = 14
    buf[16384] = 15
    buf[20479] = 16
    return builtin.to[i64](buf[0]) + builtin.to[i64](buf[4095]) +
           builtin.to[i64](buf[4096]) + builtin.to[i64](buf[8191]) +
           builtin.to[i64](buf[16384]) + builtin.to[i64](buf[20479])
}

fn main() {
    print_i64(touch_pages())
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-bs6-a64-") as td:
            root = Path(td)
            src = root / "probe.kova"
            src.write_text(src_text)
            obj = root / "probe.o"
            exe = root / "probe"
            cache = root / "cache"

            ro = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct-strict", "--opt=0",
                    "--emit-obj", str(src), "-o", str(obj), "--global-cache-dir", str(cache),
                ],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(ro.returncode, 0, ro.stdout + ro.stderr)
            if self.objdump:
                dis = run_cmd([self.objdump, "-d", str(obj)])
                self.assertEqual(dis.returncode, 0, dis.stdout + dis.stderr)
                self.assertIn("str\txzr, [sp]", dis.stdout, "large frame must probe pages with str xzr, [sp]")
            if self.dwarfdump:
                # Verify ELF64 .eh_frame emits DW_CFA_remember_state / DW_CFA_restore_state around the probe stub.
                elf_obj = root / "probe_linux.o"
                rl = run_cmd(
                    [
                        str(self.kova), "build", "--backend=direct-strict", "--opt=0",
                        "--emit-obj", "--target=aarch64-unknown-linux-gnu",
                        str(src), "-o", str(elf_obj), "--global-cache-dir", str(cache),
                    ],
                    env=base_env(self.kova, cache),
                )
                self.assertEqual(rl.returncode, 0, rl.stdout + rl.stderr)
                ver = run_cmd([self.dwarfdump, "--verify", str(elf_obj)])
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("No errors.", ver.stdout)
                eh = run_cmd([self.dwarfdump, "--eh-frame", str(elf_obj)])
                self.assertEqual(eh.returncode, 0, eh.stdout + eh.stderr)
                self.assertIn("DW_CFA_remember_state", eh.stdout, "probe stub must save pre-epilogue CFI state")
                self.assertIn("DW_CFA_restore_state", eh.stdout, "probe stub must restore pre-epilogue CFI state")

            rb = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct-strict", "--opt=0",
                    str(src), "-o", str(exe), "--global-cache-dir", str(cache),
                ],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
            out = run_cmd([str(exe)])
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(out.stdout, "81\n")


if __name__ == "__main__":
    unittest.main()
