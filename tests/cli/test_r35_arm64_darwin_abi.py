"""Regression tests for R35 PR-05: Darwin ARM64 standalone narrow scalar
stack argument packing vs. split aggregate field layout.

Verifies:
1. Cross-target object emission for arm64-apple-darwin (Mach-O) and
   aarch64-unknown-linux-gnu (ELF64) under `--backend=direct-strict`.
2. On Apple Silicon (macOS arm64), bidirectional mixed-backend ABI execution:
   - Direct caller -> Clang C callee (u8x4, u8/u16/u8, boolx2, i8/i16/i8, extern String + narrow scalars)
   - Clang C caller -> Direct callee (u8x4, u8/u16/u8, boolx2, i8/i16/i8)
   - Direct caller -> LLVM Kova callee AND LLVM Kova caller -> Direct callee
     (u8x4, u8/u16/u8, boolx2, {u8,u8} aggregate, two internal Strings).
"""

from __future__ import annotations

import os
from pathlib import Path
import platform
import struct
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
IS_APPLE_SILICON = platform.system() == "Darwin" and platform.machine() in (
    "arm64",
    "aarch64",
)


def resolve_kova_bin() -> Path | None:
    env_bin = os.environ.get("KOVA_BIN", "")
    if env_bin:
        cand = Path(env_bin).resolve()
        return cand if cand.is_file() else None
    for cand in (
        ROOT / "build" / "kova",
        ROOT / "build" / "kova-stage3",
        ROOT / "build" / "kova-m22-arm64",
    ):
        if cand.is_file():
            return cand.resolve()
    return None


def resolve_rt_lib() -> str:
    env_rt = os.environ.get("KEEL_RT_LIB", "")
    if env_rt and Path(env_rt).exists():
        return env_rt
    cand = ROOT / "build" / "libkeel_rt.a"
    if cand.exists():
        return str(cand)
    return ""


def make_env(cache_dir: Path, rt_lib: str = "") -> dict[str, str]:
    env = {
        **os.environ,
        "KEEL_SOURCE_ROOT": str(ROOT),
        "KOVA_STD_DIR": str(ROOT / "std"),
        "KEEL_STD_DIR": str(ROOT / "std"),
        "KOVA_NO_CACHE": "1",
        "KOVA_DIRECT_TRACE": "1",
        "KOVA_GLOBAL_CACHE_DIR": str(cache_dir / "global"),
        "KEEL_GLOBAL_CACHE_DIR": str(cache_dir / "global"),
        "KOVA_LOCAL_CACHE_DIR": str(cache_dir / "local"),
        "KEEL_LOCAL_CACHE_DIR": str(cache_dir / "local"),
    }
    if rt_lib:
        env["KEEL_RT_LIB"] = rt_lib
    return env


CROSS_EMIT_SOURCE = """package r35_darwin_abi_cross

pub struct PairU8 {
    pub a: u8,
    pub b: u8,
}

pub fn check_u8x4(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: u8, s1: u8, s2: u8, s3: u8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 1000000
        + builtin.to[i64](s0) * 10000
        + builtin.to[i64](s1) * 100
        + builtin.to[i64](s2) * 10
        + builtin.to[i64](s3)
}

pub fn check_u8_u16_u8(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: u8, s1: u16, s2: u8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 100000000
        + builtin.to[i64](s0) * 1000000
        + builtin.to[i64](s1) * 1000
        + builtin.to[i64](s2)
}

pub fn check_bool2(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    b0: bool, b1: bool,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    let v0: i64 = if b0 { 10 } else { 0 }
    let v1: i64 = if b1 { 1 } else { 0 }
    return gp * 100 + v0 + v1
}

pub fn check_pair_u8(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    p: PairU8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 10000 + builtin.to[i64](p.a) * 100 + builtin.to[i64](p.b)
}

pub fn check_two_strings(s1: String, s2: String) -> i64 {
    let mut score: i64 = 0
    if s1 == "first-string" { score += 100 }
    if s2 == "second-string-payload" { score += 23 }
    return score
}

fn main() {
    print_i64(check_u8x4(1, 2, 3, 4, 5, 6, 7, 8, 11, 22, 33, 44))
    print_i64(check_u8_u16_u8(1, 2, 3, 4, 5, 6, 7, 8, 9, 4660, 77))
    print_i64(check_bool2(1, 2, 3, 4, 5, 6, 7, 8, true, false))
    print_i64(check_pair_u8(1, 2, 3, 4, 5, 6, 7, 8, PairU8 { a: 55, b: 66 }))
    print_i64(check_two_strings("first-string", "second-string-payload"))
}
"""


class DirectAarch64DarwinAbiCrossEmitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        if cls.kova is None:
            raise unittest.SkipTest("Set KOVA_BIN or build build/kova to run CLI tests")
        cls.rt_lib = resolve_rt_lib()

    def test_cross_emit_darwin_macho_and_linux_elf(self) -> None:
        assert self.kova is not None
        with tempfile.TemporaryDirectory(prefix="r35-arm64-cross-") as td:
            p = Path(td)
            src = p / "abi_cases.kova"
            src.write_text(CROSS_EMIT_SOURCE, encoding="utf-8")

            macho_obj = p / "abi_darwin.o"
            r_mac = subprocess.run(
                [
                    str(self.kova),
                    "build",
                    "--backend=direct-strict",
                    "--opt=0",
                    "--emit-obj",
                    "--target=arm64-apple-darwin",
                    str(src),
                    "-o",
                    str(macho_obj),
                ],
                env=make_env(p / "cache-mac", self.rt_lib),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(
                r_mac.returncode,
                0,
                f"arm64-apple-darwin direct-strict emit failed:\n{r_mac.stdout}\n{r_mac.stderr}",
            )
            self.assertIn("backend=direct-aarch64", r_mac.stderr)
            mac_bytes = macho_obj.read_bytes()
            self.assertEqual(mac_bytes[:4], b"\xcf\xfa\xed\xfe")
            cputype = struct.unpack_from("<I", mac_bytes, 4)[0]
            self.assertEqual(cputype, 0x0100000C)  # CPU_TYPE_ARM64

            elf_obj = p / "abi_linux.o"
            r_elf = subprocess.run(
                [
                    str(self.kova),
                    "build",
                    "--backend=direct-strict",
                    "--opt=0",
                    "--emit-obj",
                    "--target=aarch64-unknown-linux-gnu",
                    str(src),
                    "-o",
                    str(elf_obj),
                ],
                env=make_env(p / "cache-elf", self.rt_lib),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(
                r_elf.returncode,
                0,
                f"aarch64-unknown-linux-gnu direct-strict emit failed:\n{r_elf.stdout}\n{r_elf.stderr}",
            )
            elf_bytes = elf_obj.read_bytes()
            self.assertEqual(elf_bytes[:4], b"\x7fELF")
            e_type, e_machine = struct.unpack_from("<HH", elf_bytes, 16)
            self.assertEqual(e_type, 1)    # ET_REL
            self.assertEqual(e_machine, 183)  # EM_AARCH64


@unittest.skipUnless(
    IS_APPLE_SILICON,
    "Apple Silicon macOS arm64 bidirectional mixed-backend ABI verification",
)
class DirectAarch64DarwinAbiMixedE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        if cls.kova is None:
            raise unittest.SkipTest("Set KOVA_BIN or build build/kova to run CLI tests")
        cls.rt_lib = resolve_rt_lib()

    def test_01_direct_caller_to_clang_c_callee(self) -> None:
        assert self.kova is not None
        c_source = """
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

int64_t c_u8x4(
    int64_t a0, int64_t a1, int64_t a2, int64_t a3,
    int64_t a4, int64_t a5, int64_t a6, int64_t a7,
    uint8_t s0, uint8_t s1, uint8_t s2, uint8_t s3
) {
    int64_t gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7;
    return gp * 100000000LL
        + (int64_t)s0 * 1000000LL
        + (int64_t)s1 * 10000LL
        + (int64_t)s2 * 100LL
        + (int64_t)s3;
}

int64_t c_u8_u16_u8(
    int64_t a0, int64_t a1, int64_t a2, int64_t a3,
    int64_t a4, int64_t a5, int64_t a6, int64_t a7,
    uint8_t s0, uint16_t s1, uint8_t s2
) {
    int64_t gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7;
    return gp * 10000000000LL
        + (int64_t)s0 * 100000000LL
        + (int64_t)s1 * 1000LL
        + (int64_t)s2;
}

int64_t c_bool2(
    int64_t a0, int64_t a1, int64_t a2, int64_t a3,
    int64_t a4, int64_t a5, int64_t a6, int64_t a7,
    bool b0, bool b1
) {
    int64_t gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7;
    return gp * 100LL + (b0 ? 10LL : 0LL) + (b1 ? 1LL : 0LL);
}

int64_t c_signed_narrow(
    int64_t a0, int64_t a1, int64_t a2, int64_t a3,
    int64_t a4, int64_t a5, int64_t a6, int64_t a7,
    int8_t s0, int16_t s1, int8_t s2
) {
    int64_t gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7;
    return gp * 1000000LL + (int64_t)s0 * 10000LL + (int64_t)s1 * 10LL + (int64_t)s2;
}

int64_t c_ext_str_and_narrow(
    int64_t a0, int64_t a1, int64_t a2, int64_t a3,
    int64_t a4, int64_t a5, int64_t a6, const char* text,
    uint8_t s0, uint16_t s1, bool b0
) {
    int64_t gp = a0 + a1 + a2 + a3 + a4 + a5 + a6;
    int64_t ok = (text != NULL && strcmp(text, "extern-c-ok") == 0) ? 1 : 0;
    return gp * 100000000LL + ok * 10000000LL
        + (int64_t)s0 * 100000LL + (int64_t)s1 * 10LL + (b0 ? 1LL : 0LL);
}

int64_t c_narrow_enum(
    int64_t a0, int64_t a1, int64_t a2, int64_t a3,
    int64_t a4, int64_t a5, int64_t a6, int64_t a7,
    uint8_t e0, uint8_t e1, uint8_t e2
) {
    int64_t gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7;
    return gp * 1000000LL + (int64_t)e0 * 10000LL + (int64_t)e1 * 100LL + (int64_t)e2;
}
"""
        kova_caller = """
extern "C" fn c_u8x4(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: u8, s1: u8, s2: u8, s3: u8,
) -> i64

extern "C" fn c_u8_u16_u8(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: u8, s1: u16, s2: u8,
) -> i64

extern "C" fn c_bool2(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    b0: bool, b1: bool,
) -> i64

extern "C" fn c_signed_narrow(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: i8, s1: i16, s2: i8,
) -> i64

extern "C" fn c_ext_str_and_narrow(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, text: String,
    s0: u8, s1: u16, b0: bool,
) -> i64

@repr(.u8)
enum ByteTag { First, Second, Third }

extern "C" fn c_narrow_enum(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    e0: ByteTag, e1: ByteTag, e2: ByteTag,
) -> i64

fn main() {
    unsafe {
        print_i64(c_u8x4(1, 2, 3, 4, 5, 6, 7, 8, 11, 22, 33, 44))
        print_i64(c_u8_u16_u8(1, 2, 3, 4, 5, 6, 7, 8, 9, 4660, 77))
        print_i64(c_bool2(1, 2, 3, 4, 5, 6, 7, 8, true, false))
        print_i64(c_bool2(1, 2, 3, 4, 5, 6, 7, 8, false, true))
        print_i64(c_signed_narrow(1, 2, 3, 4, 5, 6, 7, 8, -5, -300, 12))
        print_i64(c_ext_str_and_narrow(1, 2, 3, 4, 5, 6, 7, "extern-c-ok", 42, 1234, true))
        print_i64(c_narrow_enum(1, 2, 3, 4, 5, 6, 7, 8, ByteTag.Second, ByteTag.Third, ByteTag.Second))
    }
}
"""
        expected = "\n".join([
            str(36 * 100000000 + 11 * 1000000 + 22 * 10000 + 33 * 100 + 44),
            str(36 * 10000000000 + 9 * 100000000 + 4660 * 1000 + 77),
            str(36 * 100 + 10),
            str(36 * 100 + 1),
            str(36 * 1000000 + (-5) * 10000 + (-300) * 10 + 12),
            str(28 * 100000000 + 10000000 + 42 * 100000 + 1234 * 10 + 1),
            str(36 * 1000000 + 1 * 10000 + 2 * 100 + 1),
        ]) + "\n"

        with tempfile.TemporaryDirectory(prefix="r35-dir-to-c-") as td:
            p = Path(td)
            c_file = p / "c_callees.c"
            c_obj = p / "c_callees.o"
            c_file.write_text(c_source, encoding="utf-8")
            subprocess.run(
                ["clang", "-O2", "-c", str(c_file), "-o", str(c_obj)],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )

            k_file = p / "caller.kova"
            k_file.write_text(kova_caller, encoding="utf-8")

            for backend in ("direct-strict", "llvm"):
                exe = p / f"app_{backend.replace('-', '_')}"
                b = subprocess.run(
                    [
                        str(self.kova),
                        "build",
                        f"--backend={backend}",
                        "--opt=0",
                        str(k_file),
                        f"--link-lib={c_obj}",
                        "-o",
                        str(exe),
                    ],
                    env=make_env(p / f"cache-{backend}", self.rt_lib),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(
                    b.returncode, 0, f"{backend} build failed:\n{b.stdout}\n{b.stderr}"
                )
                if backend == "direct-strict":
                    self.assertIn("backend=direct-aarch64", b.stderr)
                run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 0, f"{backend} run failed:\n{run.stderr}")
                self.assertEqual(run.stdout, expected, f"{backend} stdout mismatch")

    def test_02_clang_c_caller_to_direct_callee(self) -> None:
        assert self.kova is not None
        kova_callees = """
pub fn direct_u8x4(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: u8, s1: u8, s2: u8, s3: u8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 100000000
        + builtin.to[i64](s0) * 1000000
        + builtin.to[i64](s1) * 10000
        + builtin.to[i64](s2) * 100
        + builtin.to[i64](s3)
}

pub fn direct_u8_u16_u8(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: u8, s1: u16, s2: u8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 10000000000
        + builtin.to[i64](s0) * 100000000
        + builtin.to[i64](s1) * 1000
        + builtin.to[i64](s2)
}

pub fn direct_bool2(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    b0: bool, b1: bool,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    let v0: i64 = if b0 { 10 } else { 0 }
    let v1: i64 = if b1 { 1 } else { 0 }
    return gp * 100 + v0 + v1
}

pub fn direct_signed_narrow(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: i8, s1: i16, s2: i8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 1000000
        + builtin.to[i64](s0) * 10000
        + builtin.to[i64](s1) * 10
        + builtin.to[i64](s2)
}
"""
        with tempfile.TemporaryDirectory(prefix="r35-c-to-dir-") as td:
            p = Path(td)
            k_file = p / "direct_callees.kova"
            k_obj = p / "direct_callees.o"
            k_file.write_text(kova_callees, encoding="utf-8")

            b = subprocess.run(
                [
                    str(self.kova),
                    "build",
                    "--backend=direct-strict",
                    "--opt=0",
                    "--emit-obj",
                    str(k_file),
                    "-o",
                    str(k_obj),
                ],
                env=make_env(p / "cache-direct", self.rt_lib),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(b.returncode, 0, f"direct-strict emit-obj failed:\n{b.stdout}\n{b.stderr}")
            self.assertIn("backend=direct-aarch64", b.stderr)

            nm = subprocess.run(
                ["nm", "-g", "-U", str(k_obj)],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )

            def find_c_sym(suffix: str) -> str:
                for line in nm.stdout.splitlines():
                    parts = line.split()
                    if not parts:
                        continue
                    sym = parts[-1]
                    if sym.endswith(suffix) and not sym.endswith("$impl"):
                        return sym[1:] if sym.startswith("_") else sym
                raise AssertionError(f"Could not find symbol ending with {suffix} in:\n{nm.stdout}")

            sym_u8x4 = find_c_sym("direct_u8x4")
            sym_u8_u16_u8 = find_c_sym("direct_u8_u16_u8")
            sym_bool2 = find_c_sym("direct_bool2")
            sym_signed = find_c_sym("direct_signed_narrow")

            c_driver = f"""
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

extern int64_t {sym_u8x4}(
    int64_t, int64_t, int64_t, int64_t, int64_t, int64_t, int64_t, int64_t,
    uint8_t, uint8_t, uint8_t, uint8_t
);
extern int64_t {sym_u8_u16_u8}(
    int64_t, int64_t, int64_t, int64_t, int64_t, int64_t, int64_t, int64_t,
    uint8_t, uint16_t, uint8_t
);
extern int64_t {sym_bool2}(
    int64_t, int64_t, int64_t, int64_t, int64_t, int64_t, int64_t, int64_t,
    bool, bool
);
extern int64_t {sym_signed}(
    int64_t, int64_t, int64_t, int64_t, int64_t, int64_t, int64_t, int64_t,
    int8_t, int16_t, int8_t
);

int main(void) {{
    printf("%lld\\n", (long long){sym_u8x4}(1, 2, 3, 4, 5, 6, 7, 8, 11, 22, 33, 44));
    printf("%lld\\n", (long long){sym_u8_u16_u8}(1, 2, 3, 4, 5, 6, 7, 8, 9, 4660, 77));
    printf("%lld\\n", (long long){sym_bool2}(1, 2, 3, 4, 5, 6, 7, 8, true, false));
    printf("%lld\\n", (long long){sym_bool2}(1, 2, 3, 4, 5, 6, 7, 8, false, true));
    printf("%lld\\n", (long long){sym_signed}(1, 2, 3, 4, 5, 6, 7, 8, -5, -300, 12));
    return 0;
}}
"""
            c_file = p / "c_caller.c"
            c_file.write_text(c_driver, encoding="utf-8")
            exe = p / "c_to_direct"
            link_cmd = ["clang", "-O2", str(c_file), str(k_obj), "-o", str(exe)]
            if self.rt_lib:
                link_cmd.append(self.rt_lib)
            subprocess.run(link_cmd, check=True, capture_output=True, text=True, timeout=60)

            run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, f"c_to_direct failed:\n{run.stderr}")
            expected = "\n".join([
                str(36 * 100000000 + 11 * 1000000 + 22 * 10000 + 33 * 100 + 44),
                str(36 * 10000000000 + 9 * 100000000 + 4660 * 1000 + 77),
                str(36 * 100 + 10),
                str(36 * 100 + 1),
                str(36 * 1000000 + (-5) * 10000 + (-300) * 10 + 12),
            ]) + "\n"
            self.assertEqual(run.stdout, expected)

    def test_03_bidirectional_direct_and_llvm_kova_modules(self) -> None:
        assert self.kova is not None
        lib_source = """package r35_abi_lib

pub struct PairU8 {
    pub a: u8,
    pub b: u8,
}

pub fn check_u8x4(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: u8, s1: u8, s2: u8, s3: u8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 100000000
        + builtin.to[i64](s0) * 1000000
        + builtin.to[i64](s1) * 10000
        + builtin.to[i64](s2) * 100
        + builtin.to[i64](s3)
}

pub fn check_u8_u16_u8(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    s0: u8, s1: u16, s2: u8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 10000000000
        + builtin.to[i64](s0) * 100000000
        + builtin.to[i64](s1) * 1000
        + builtin.to[i64](s2)
}

pub fn check_bool2(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    b0: bool, b1: bool,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    let v0: i64 = if b0 { 10 } else { 0 }
    let v1: i64 = if b1 { 1 } else { 0 }
    return gp * 100 + v0 + v1
}

pub fn check_pair_u8(
    a0: i64, a1: i64, a2: i64, a3: i64, a4: i64, a5: i64, a6: i64, a7: i64,
    p: PairU8,
) -> i64 {
    let gp = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7
    return gp * 10000 + builtin.to[i64](p.a) * 100 + builtin.to[i64](p.b)
}

pub fn check_two_strings(s1: String, s2: String) -> i64 {
    let mut score: i64 = 0
    if s1 == "first-string" { score += 100 }
    if s2 == "second-string-payload" { score += 23 }
    return score
}
"""
        consumer_source = """@qualified_imports
package r35_abi_consumer

import r35_abi_lib

fn main() {
    print_i64(r35_abi_lib.check_u8x4(1, 2, 3, 4, 5, 6, 7, 8, 11, 22, 33, 44))
    print_i64(r35_abi_lib.check_u8_u16_u8(1, 2, 3, 4, 5, 6, 7, 8, 9, 4660, 77))
    print_i64(r35_abi_lib.check_bool2(1, 2, 3, 4, 5, 6, 7, 8, true, false))
    print_i64(r35_abi_lib.check_pair_u8(1, 2, 3, 4, 5, 6, 7, 8, r35_abi_lib.PairU8 { a: 55, b: 66 }))
    print_i64(r35_abi_lib.check_two_strings("first-string", "second-string-payload"))
}
"""
        expected = "\n".join([
            str(36 * 100000000 + 11 * 1000000 + 22 * 10000 + 33 * 100 + 44),
            str(36 * 10000000000 + 9 * 100000000 + 4660 * 1000 + 77),
            str(36 * 100 + 10),
            str(36 * 10000 + 55 * 100 + 66),
            "123",
        ]) + "\n"

        with tempfile.TemporaryDirectory(prefix="r35-kova-mixed-") as td:
            p = Path(td)
            lib_file = p / "r35_abi_lib.kova"
            lib_file.write_text(lib_source, encoding="utf-8")

            bmeta = subprocess.run(
                [str(self.kova), "check", str(lib_file), "--emit-bmeta"],
                cwd=p,
                env=make_env(p / "cache-bmeta", self.rt_lib),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(bmeta.returncode, 0, f"emit-bmeta failed:\n{bmeta.stdout}\n{bmeta.stderr}")
            (p / "r35_abi_lib.bmeta").write_text(bmeta.stdout, encoding="utf-8")

            lib_llvm_obj = p / "r35_abi_lib_llvm.o"
            lib_direct_obj = p / "r35_abi_lib_direct.o"
            for backend, out_obj in (("llvm", lib_llvm_obj), ("direct-strict", lib_direct_obj)):
                r = subprocess.run(
                    [
                        str(self.kova),
                        "build",
                        f"--backend={backend}",
                        "--opt=0",
                        "--emit-obj",
                        str(lib_file),
                        "-o",
                        str(out_obj),
                    ],
                    cwd=p,
                    env=make_env(p / f"cache-lib-{backend}", self.rt_lib),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(r.returncode, 0, f"lib {backend} failed:\n{r.stdout}\n{r.stderr}")
                if backend == "direct-strict":
                    self.assertIn("backend=direct-aarch64", r.stderr)

            # Force consumer to link against the precompiled library object via .bmeta.
            lib_file.unlink()
            consumer_file = p / "consumer.kova"
            consumer_file.write_text(consumer_source, encoding="utf-8")

            for name, caller_backend, lib_obj in (
                ("direct_caller_llvm_callee", "direct-strict", lib_llvm_obj),
                ("llvm_caller_direct_callee", "llvm", lib_direct_obj),
            ):
                exe = p / name
                r = subprocess.run(
                    [
                        str(self.kova),
                        "build",
                        f"--backend={caller_backend}",
                        "--opt=0",
                        str(consumer_file),
                        f"--link-lib={lib_obj}",
                        "-o",
                        str(exe),
                    ],
                    cwd=p,
                    env=make_env(p / f"cache-{name}", self.rt_lib),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(r.returncode, 0, f"{name} build failed:\n{r.stdout}\n{r.stderr}")
                if caller_backend == "direct-strict":
                    self.assertIn("backend=direct-aarch64", r.stderr)
                run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 0, f"{name} run failed:\n{run.stderr}")
                self.assertEqual(run.stdout, expected, f"{name} stdout mismatch")


if __name__ == "__main__":
    unittest.main()
