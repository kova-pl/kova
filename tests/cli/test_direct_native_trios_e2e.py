"""Tri-OS Direct Native E2E, Binary Inspection & Direct<->LLVM Cross-Shard ABI Suite.

Covers:
1. Host macOS ARM64 Direct Native E2E (multi-file `-O0` debug build, DWARF5 + `__compact_unwind`,
   `dsymutil`, `--release-symbols=none`, parity with `--backend=llvm`).
2. Cross-target ELF64 object emission & binary inspection (`aarch64-unknown-linux-gnu/musl`,
   `x86_64-unknown-linux-gnu/musl`) via `llvm-readobj` (ELF64 header, zero text relocations) and
   `llvm-dwarfdump` (`--verify`, `--eh-frame`, `--debug-line`). Execution subtests skip cleanly on
   non-matching host OS while object-level verification always runs.
3. Bidirectional Direct <-> LLVM cross-shard ABI qualification (`LLVM->LLVM`, `Direct->Direct`,
   `Direct->LLVM`, `LLVM->Direct`) across separate package `.o` shards with no cross-shard inlining,
   covering structs, mixed int/f64 aggregates, `%keel.text` (`String`), `Option`, `Result`,
   function values, and capturing closures.
4. Driver debug / split-DWARF gate & cache invalidation regressions (`--backend=direct` vs
   `--backend=llvm`, `KOVA_DEBUG_BACKEND` override, and Linux split-DWARF vs inline DWARF5).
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

LLVM_SEARCH_PATHS = os.pathsep.join(
    [
        "/opt/homebrew/opt/llvm@23/bin",
        "/opt/homebrew/opt/llvm/bin",
        "/usr/local/opt/llvm/bin",
        "/usr/bin",
        "/usr/local/bin",
    ]
)

ELF_FORBIDDEN_TEXT_RELOCS = {
    "aarch64": {"R_AARCH64_ABS64", "R_AARCH64_ABS32", "R_AARCH64_ABS16"},
    "x86_64": {"R_X86_64_64", "R_X86_64_32", "R_X86_64_32S", "R_X86_64_16"},
}

MULTIFILE_LIB_SOURCE = """package math_helper

pub fn scale_add(a: i64, b: i64) -> i64 {
    let base = a * 2
    return base + b
}
"""

MULTIFILE_MAIN_SOURCE = """package main

import math_helper.{scale_add}

fn main() {
    let res = scale_add(15, 12)
    print_i64(res)
}
"""

ABI_LIB_SOURCE = """package abi_lib

pub struct Pair {
    pub a: i64,
    pub b: i64,
}

pub struct Mixed {
    pub tag: i64,
    pub x: f64,
    pub y: i64,
    pub z: f64,
}

pub fn make_pair(a: i64, b: i64) -> Pair {
    return Pair { a: a, b: b }
}

pub fn sum_pair(p: Pair) -> i64 {
    return p.a * 3 + p.b * 5
}

pub fn mix_floats(m: Mixed) -> f64 {
    return m.x + builtin.lossy_to[f64](m.y) * 0.5 + m.z
}

pub fn greet(prefix: String, name: String) -> String {
    return prefix + ":" + name
}

pub fn maybe_double(v: i64) -> Option[i64] {
    if v < 0 { return None }
    return Some(v * 2)
}

pub fn checked_div(a: i64, b: i64) -> Result[i64, String] {
    if b == 0 { return Err("div0") }
    return Ok(a / b)
}

pub fn apply_fn(x: i64, f: fn(i64) -> i64) -> i64 {
    return f(x) + 1
}

pub fn apply_closure(x: i64, offset: i64) -> i64 {
    let add = |n: i64| n + offset
    return apply_fn(x, add)
}
"""

ABI_MAIN_SOURCE = """package main

import abi_lib.{Pair, Mixed, make_pair, sum_pair, mix_floats, greet, maybe_double, checked_div, apply_fn, apply_closure}

fn triple(x: i64) -> i64 {
    return x * 3
}

fn main() {
    let p = make_pair(7, 11)
    print_i64(sum_pair(p))
    let m = Mixed { tag: 1, x: 1.5, y: 4, z: 2.25 }
    print_i64(builtin.lossy_to[i64](mix_floats(m) * 4.0))
    print(greet("hi", "kova") + "\\n")
    match maybe_double(6) {
        Some(v) => print_i64(v),
        None => print_i64(-1),
    }
    match maybe_double(-2) {
        Some(v) => print_i64(v),
        None => print_i64(-9),
    }
    match checked_div(20, 4) {
        Ok(v) => print_i64(v),
        Err(_) => print_i64(-1),
    }
    match checked_div(20, 0) {
        Ok(_) => print_i64(-1),
        Err(msg) => print(msg + "\\n"),
    }
    print_i64(apply_fn(10, triple))
    print_i64(apply_closure(10, 5))
    let scale = 4
    let bump = 3
    let cross_env = |n: i64| n * scale + bump
    print_i64(apply_fn(9, cross_env))
}
"""

EXPECTED_ABI_OUTPUT = "\n".join(
    ["76", "23", "hi:kova", "12", "-9", "5", "div0", "31", "16", "40"]
) + "\n"

CROSS_TARGET_SOURCE = """package main

fn add_scaled(a: i64, b: i64) -> i64 {
    let sum = a + b
    return sum * 2
}

fn main() {
    print_i64(add_scaled(10, 11))
}
"""


def resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN", "")
    if env_bin:
        return Path(env_bin).resolve()
    for cand in (
        Path("/private/tmp/vt-build-oneshot/bin/kova"),
        ROOT / "build" / "kova-m22-arm64",
        ROOT / "build" / "kova-stage3",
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
        kova_bin.parent.parent / "rt" / "libkova_rt.a",
        ROOT / "build" / "libkova_rt.a",
    ):
        if cand.exists():
            return str(cand.resolve())
    return ""


def find_tool(name: str) -> str | None:
    return shutil.which(name) or shutil.which(name, path=LLVM_SEARCH_PATHS)


def is_darwin_arm64() -> bool:
    return platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64")


def is_linux_arch(arch: str) -> bool:
    if platform.system() != "Linux":
        return False
    m = platform.machine().lower()
    if arch == "aarch64":
        return m in ("aarch64", "arm64")
    if arch == "x86_64":
        return m in ("x86_64", "amd64")
    return False


def base_env(kova_bin: Path, cache_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("KOVA_DEBUG_BACKEND", None)
    env.pop("KOVA_COMPILER_DEV", None)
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


def find_text_relocs(readobj_output: str) -> list[str]:
    relocs: list[str] = []
    in_text_rela = False
    for line in readobj_output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Section (") and ".rela" in stripped:
            in_text_rela = stripped.endswith(".rela.text {") or ".rela.text " in stripped
            continue
        if in_text_rela and stripped == "}":
            in_text_rela = False
            continue
        if in_text_rela and stripped:
            parts = stripped.split()
            if len(parts) >= 2:
                relocs.append(parts[1])
    return relocs


def classify_package_objects(cache_dir: Path, nm_tool: str) -> dict[str, Path]:
    """Identify cached package `.o` files by their globally defined symbols."""
    result: dict[str, Path] = {}
    objs = sorted((cache_dir / "m22-obj").rglob("*.o"))
    extras: list[Path] = []
    for obj in objs:
        nm = run_cmd([nm_tool, "--defined-only", "-g", str(obj)])
        if nm.returncode != 0:
            nm = run_cmd([nm_tool, "-g", str(obj)])
        syms = nm.stdout
        if "abi_lib__make_pair" in syms:
            result["abi_lib"] = obj
        elif "kova_fn_main" in syms:
            result["main"] = obj
        else:
            extras.append(obj)
    if extras:
        for idx, obj in enumerate(extras):
            result[f"extra_{idx}"] = obj
    return result


class TestHostMacOsArm64DirectE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.dwarfdump = find_tool("llvm-dwarfdump")
        cls.objdump = find_tool("llvm-objdump")

    @unittest.skipUnless(is_darwin_arm64(), "requires native macOS ARM64 host")
    def test_multifile_direct_strict_dwarf5_and_unwind(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-trios-mac-") as td:
            root = Path(td)
            (root / "math_helper.kova").write_text(MULTIFILE_LIB_SOURCE)
            main_src = root / "main.kova"
            main_src.write_text(MULTIFILE_MAIN_SOURCE)

            for backend in ("direct", "direct-strict"):
                exe = root / f"app_{backend}"
                cache = root / f"cache_{backend}"
                env = base_env(self.kova, cache)
                res = run_cmd(
                    [str(self.kova), "build", f"--backend={backend}", "--opt=0", str(main_src), "-o", str(exe), "--global-cache-dir", str(cache)],
                    env=env,
                )
                self.assertEqual(res.returncode, 0, f"{backend} build failed:\n{res.stdout}\n{res.stderr}")
                self.assertIn("backend=direct-aarch64", res.stderr, f"expected direct-aarch64 trace:\n{res.stderr}")
                run = run_cmd([str(exe)])
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, "42\n")

                # Inspect cached objects for both packages (main + math_helper)
                objs = sorted((cache / "m22-obj").rglob("*.o"))
                self.assertGreaterEqual(len(objs), 2, f"expected >=2 package objects, got {objs}")
                saw_helper = False
                saw_main = False
                for obj in objs:
                    if self.dwarfdump:
                        ver = run_cmd([self.dwarfdump, "--verify", str(obj)])
                        self.assertEqual(ver.returncode, 0, f"dwarfdump verify failed for {obj}:\n{ver.stdout}\n{ver.stderr}")
                        self.assertIn("No errors.", ver.stdout)
                        info = run_cmd([self.dwarfdump, "--debug-info", "--debug-line", str(obj)])
                        self.assertEqual(info.returncode, 0, info.stderr)
                        self.assertIn("version = 0x0005", info.stdout)
                        self.assertIn("DW_TAG_compile_unit", info.stdout)
                        self.assertIn("DW_TAG_subprogram", info.stdout)
                        if "math_helper.kova" in info.stdout:
                            saw_helper = True
                        if "main.kova" in info.stdout:
                            saw_main = True
                    if self.objdump:
                        uw = run_cmd([self.objdump, "--macho", "--unwind-info", str(obj)])
                        self.assertEqual(uw.returncode, 0, uw.stderr)
                        self.assertIn("__compact_unwind", uw.stdout)
                        self.assertRegex(uw.stdout, r"compact encoding:\s+0x0400000[0-9a-f]")
                if self.dwarfdump:
                    self.assertTrue(saw_main, "expected main.kova DWARF5 line table")
                    self.assertTrue(saw_helper, "expected math_helper.kova DWARF5 line table")

                    ver_exe = run_cmd([self.dwarfdump, "--verify", str(exe)])
                    self.assertEqual(ver_exe.returncode, 0, f"exe dwarfdump verify failed:\n{ver_exe.stdout}\n{ver_exe.stderr}")
                    if find_tool("dsymutil"):
                        dsym = root / f"app_{backend}.dSYM"
                        ds = run_cmd(["dsymutil", str(exe), "-o", str(dsym)])
                        self.assertEqual(ds.returncode, 0, ds.stderr)
                        self.assertNotRegex(ds.stdout + ds.stderr, r"(?i)warning:")
                        ver_dsym = run_cmd([self.dwarfdump, "--verify", str(dsym)])
                        self.assertEqual(ver_dsym.returncode, 0, ver_dsym.stdout + ver_dsym.stderr)

            # Verify parity against LLVM backend
            exe_llvm = root / "app_llvm"
            cache_llvm = root / "cache_llvm"
            res_llvm = run_cmd(
                [str(self.kova), "build", "--backend=llvm", "--opt=0", str(main_src), "-o", str(exe_llvm), "--global-cache-dir", str(cache_llvm)],
                env=base_env(self.kova, cache_llvm),
            )
            self.assertEqual(res_llvm.returncode, 0, res_llvm.stdout + res_llvm.stderr)
            run_llvm = run_cmd([str(exe_llvm)])
            self.assertEqual(run_llvm.returncode, 0)
            self.assertEqual(run_llvm.stdout, "42\n")

    @unittest.skipUnless(is_darwin_arm64(), "requires native macOS ARM64 host")
    def test_release_symbols_none_strips_dwarf(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-trios-strip-") as td:
            root = Path(td)
            src = root / "main.kova"
            src.write_text(CROSS_TARGET_SOURCE)
            obj = root / "main.o"
            exe = root / "main"
            cache = root / "cache"
            res = run_cmd(
                [str(self.kova), "build", "--backend=direct-strict", "--release-symbols=none", str(src), "-o", str(exe), "--keep-obj", str(obj), "--global-cache-dir", str(cache)],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            otool = run_cmd(["otool", "-l", str(obj)])
            self.assertEqual(otool.returncode, 0, otool.stderr)
            self.assertNotIn("__DWARF", otool.stdout)
            if self.objdump:
                uw = run_cmd([self.objdump, "--macho", "--unwind-info", str(obj)])
                self.assertEqual(uw.returncode, 0, uw.stderr)
                self.assertIn("__compact_unwind", uw.stdout)


class TestCrossTargetElf64Objects(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.readobj = find_tool("llvm-readobj")
        cls.dwarfdump = find_tool("llvm-dwarfdump")

    def _inspect_elf64(self, obj: Path, arch: str, require_dwarf5: bool) -> None:
        self.assertTrue(obj.exists() and obj.stat().st_size > 0, f"missing object {obj}")
        data = obj.read_bytes()
        self.assertEqual(data[:4], b"\x7fELF", f"not an ELF object: {obj}")
        self.assertEqual(data[4], 2, f"not ELF64: {obj}")

        if self.readobj:
            ro = run_cmd([self.readobj, "-h", "-S", "-r", str(obj)])
            self.assertEqual(ro.returncode, 0, f"llvm-readobj failed:\n{ro.stdout}\n{ro.stderr}")
            self.assertIn("Type: Relocatable", ro.stdout)
            expected_machine = "EM_AARCH64" if arch == "aarch64" else "EM_X86_64"
            self.assertIn(expected_machine, ro.stdout)
            text_relocs = find_text_relocs(ro.stdout)
            forbidden = ELF_FORBIDDEN_TEXT_RELOCS[arch]
            bad = [r for r in text_relocs if r in forbidden]
            self.assertEqual(bad, [], f"forbidden non-PIC text relocations in {obj}: {bad}")
            has_eh_frame = "Name: .eh_frame" in ro.stdout
            has_debug_line = "Name: .debug_line" in ro.stdout
        else:
            has_eh_frame = False
            has_debug_line = False

        if self.dwarfdump:
            ver = run_cmd([self.dwarfdump, "--verify", str(obj)])
            self.assertEqual(ver.returncode, 0, f"dwarfdump verify failed for {obj}:\n{ver.stdout}\n{ver.stderr}")
            self.assertIn("No errors.", ver.stdout)
            if require_dwarf5:
                self.assertTrue(has_eh_frame, f"expected .eh_frame section in {obj}")
                self.assertTrue(has_debug_line, f"expected .debug_line section in {obj}")
            if has_eh_frame:
                eh = run_cmd([self.dwarfdump, "--eh-frame", str(obj)])
                self.assertEqual(eh.returncode, 0, eh.stdout + eh.stderr)
                self.assertIn("CIE", eh.stdout)
                self.assertIn("FDE", eh.stdout)
            if has_debug_line:
                dl = run_cmd([self.dwarfdump, "--debug-line", str(obj)])
                self.assertEqual(dl.returncode, 0, dl.stdout + dl.stderr)
                self.assertRegex(dl.stdout, r"version\s*[:=]\s*(?:5|0x0005)\b")

    def test_linux_aarch64_direct_strict_elf64(self) -> None:
        require_dwarf5 = os.environ.get("KOVA_REQUIRE_ELF_DWARF5") == "1"
        for triple in ("aarch64-unknown-linux-gnu", "aarch64-unknown-linux-musl"):
            with self.subTest(triple=triple):
                with tempfile.TemporaryDirectory(prefix="kova-trios-la64-") as td:
                    root = Path(td)
                    src = root / "main.kova"
                    src.write_text(CROSS_TARGET_SOURCE)
                    obj = root / "main.o"
                    cache = root / "cache"
                    res = run_cmd(
                        [str(self.kova), "build", "--backend=direct-strict", "--emit-obj", f"--target={triple}", str(src), "-o", str(obj), "--global-cache-dir", str(cache)],
                        env=base_env(self.kova, cache),
                    )
                    self.assertEqual(res.returncode, 0, f"{triple} emit-obj failed:\n{res.stdout}\n{res.stderr}")
                    self.assertIn("backend=direct-aarch64", res.stderr)
                    self._inspect_elf64(obj, "aarch64", require_dwarf5=require_dwarf5)

    def test_linux_x86_64_direct_routing_and_elf64(self) -> None:
        require_dwarf5 = os.environ.get("KOVA_REQUIRE_ELF_DWARF5") == "1"
        for triple in ("x86_64-unknown-linux-gnu", "x86_64-unknown-linux-musl"):
            with self.subTest(triple=triple):
                with tempfile.TemporaryDirectory(prefix="kova-trios-lx64-") as td:
                    root = Path(td)
                    src = root / "main.kova"
                    src.write_text(CROSS_TARGET_SOURCE)
                    obj = root / "main.o"
                    cache = root / "cache"
                    res = run_cmd(
                        [str(self.kova), "build", "--backend=direct", "--emit-obj", f"--target={triple}", str(src), "-o", str(obj), "--global-cache-dir", str(cache)],
                        env=base_env(self.kova, cache),
                    )
                    self.assertEqual(res.returncode, 0, f"{triple} direct emit-obj failed:\n{res.stdout}\n{res.stderr}")
                    used_direct = "backend=direct-x86_64" in res.stderr
                    used_fallback = "direct-x86_64 fallback" in res.stderr and "backend=llvm" in res.stderr
                    self.assertTrue(
                        used_direct or used_fallback,
                        f"expected direct-x86_64 emission or fallback telemetry:\n{res.stderr}",
                    )
                    self._inspect_elf64(obj, "x86_64", require_dwarf5=require_dwarf5 and used_direct)

                    # Also verify direct-strict contract: either succeeds directly or fails cleanly.
                    obj_strict = root / "main_strict.o"
                    cache_strict = root / "cache_strict"
                    res_s = run_cmd(
                        [str(self.kova), "build", "--backend=direct-strict", "--emit-obj", f"--target={triple}", str(src), "-o", str(obj_strict), "--global-cache-dir", str(cache_strict)],
                        env=base_env(self.kova, cache_strict),
                    )
                    if res_s.returncode == 0:
                        self.assertIn("backend=direct-x86_64", res_s.stderr)
                        self._inspect_elf64(obj_strict, "x86_64", require_dwarf5=require_dwarf5)
                    else:
                        self.assertIn("direct_x86_64_fallback:", res_s.stdout + res_s.stderr)

    @unittest.skipUnless(is_linux_arch("aarch64"), "requires native Linux aarch64 host to execute")
    def test_linux_aarch64_native_execution(self) -> None:
        self._run_native_linux_exec("direct-strict")

    @unittest.skipUnless(is_linux_arch("x86_64"), "requires native Linux x86_64 host to execute")
    def test_linux_x86_64_native_execution(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-trios-linux-x64-") as td:
            root = Path(td)
            src = root / "main.kova"
            src.write_text(CROSS_TARGET_SOURCE)
            exe = root / "main"
            cache = root / "cache"
            env = base_env(self.kova, cache)

            # Cold build: supports both pre-W2-A fallback and post-W2-A direct emission.
            res = run_cmd(
                [str(self.kova), "build", "--backend=direct", "--opt=0", str(src), "-o", str(exe), "--global-cache-dir", str(cache)],
                env=env,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            used_direct = "backend=direct-x86_64" in res.stderr
            used_fallback = "direct-x86_64 fallback" in res.stderr and "backend=llvm" in res.stderr
            self.assertTrue(
                used_direct or used_fallback,
                f"expected direct-x86_64 emission or fallback telemetry:\n{res.stderr}",
            )
            self.assertEqual(list((cache / "m22-obj").rglob("*.o.dwo")), [], "Direct mode must not produce .o.dwo sidecars")
            run = run_cmd([str(exe)])
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, "42\n")

            # Warm build: must reuse cache cleanly without re-lowering.
            res_warm = run_cmd(
                [str(self.kova), "build", "--backend=direct", "--opt=0", str(src), "-o", str(exe), "--global-cache-dir", str(cache)],
                env=env,
            )
            self.assertEqual(res_warm.returncode, 0, res_warm.stdout + res_warm.stderr)
            self.assertNotIn("kova cgu emit", res_warm.stderr, f"expected warm-cache hit:\n{res_warm.stderr}")

    def _run_native_linux_exec(self, backend: str) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-trios-linux-run-") as td:
            root = Path(td)
            src = root / "main.kova"
            src.write_text(CROSS_TARGET_SOURCE)
            exe = root / "main"
            cache = root / "cache"
            res = run_cmd(
                [str(self.kova), "build", f"--backend={backend}", str(src), "-o", str(exe), "--global-cache-dir", str(cache)],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            run = run_cmd([str(exe)])
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, "42\n")


class TestBidirectionalCrossShardAbi(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.rt_lib = resolve_rt_lib(cls.kova)
        cls.cc = find_tool("clang") or find_tool("cc")
        cls.nm = find_tool("llvm-nm") or find_tool("nm")

    @unittest.skipUnless(
        is_darwin_arm64() or is_linux_arch("aarch64"),
        "requires native AArch64 host for Direct<->LLVM cross-shard execution",
    )
    def test_four_way_cross_shard_abi_matrix(self) -> None:
        self.assertIsNotNone(self.cc, "C linker (clang/cc) required")
        self.assertIsNotNone(self.nm, "nm/llvm-nm required")
        self.assertTrue(self.rt_lib, "libkova_rt.a required")

        with tempfile.TemporaryDirectory(prefix="kova-trios-abi-") as td:
            root = Path(td)
            (root / "abi_lib.kova").write_text(ABI_LIB_SOURCE)
            main_src = root / "main.kova"
            main_src.write_text(ABI_MAIN_SOURCE)

            cache_llvm = root / "cache_llvm"
            cache_direct = root / "cache_direct"
            exe_llvm_driver = root / "exe_llvm_driver"
            exe_direct_driver = root / "exe_direct_driver"

            r_llvm = run_cmd(
                [str(self.kova), "build", "--backend=llvm", "--opt=0", str(main_src), "-o", str(exe_llvm_driver), "--global-cache-dir", str(cache_llvm)],
                env=base_env(self.kova, cache_llvm),
            )
            self.assertEqual(r_llvm.returncode, 0, f"LLVM build failed:\n{r_llvm.stdout}\n{r_llvm.stderr}")
            self.assertIn("backend=llvm", r_llvm.stderr)

            r_direct = run_cmd(
                [str(self.kova), "build", "--backend=direct-strict", "--opt=0", str(main_src), "-o", str(exe_direct_driver), "--global-cache-dir", str(cache_direct)],
                env=base_env(self.kova, cache_direct),
            )
            self.assertEqual(r_direct.returncode, 0, f"Direct build failed:\n{r_direct.stdout}\n{r_direct.stderr}")
            self.assertIn("backend=direct-aarch64", r_direct.stderr)

            llvm_objs = classify_package_objects(cache_llvm, self.nm)
            direct_objs = classify_package_objects(cache_direct, self.nm)
            for key in ("main", "abi_lib"):
                self.assertIn(key, llvm_objs, f"missing {key} in LLVM cache: {llvm_objs}")
                self.assertIn(key, direct_objs, f"missing {key} in Direct cache: {direct_objs}")
            self.assertNotEqual(llvm_objs["main"].read_bytes(), direct_objs["main"].read_bytes())
            self.assertNotEqual(llvm_objs["abi_lib"].read_bytes(), direct_objs["abi_lib"].read_bytes())

            extras_llvm = [p for k, p in sorted(llvm_objs.items()) if k.startswith("extra_")]
            extras_direct = [p for k, p in sorted(direct_objs.items()) if k.startswith("extra_")]

            matrix = {
                "LLVM->LLVM": [llvm_objs["main"], llvm_objs["abi_lib"], *extras_llvm],
                "Direct->Direct": [direct_objs["main"], direct_objs["abi_lib"], *extras_direct],
                "Direct->LLVM": [direct_objs["main"], llvm_objs["abi_lib"], *extras_llvm],
                "LLVM->Direct": [llvm_objs["main"], direct_objs["abi_lib"], *extras_direct],
            }

            rt_dir = Path(self.rt_lib).parent
            link_tail = [self.rt_lib]
            for extra_rt in ("libkova_rt_core.a", "libkova_crypto_rt.a"):
                cand = rt_dir / extra_rt
                if cand.exists():
                    link_tail.append(str(cand))
            if platform.system() == "Linux":
                link_tail.extend(["-lm", "-lpthread", "-ldl"])
            elif platform.system() == "Darwin":
                link_tail.extend(["-lSystem", "-lm"])

            outputs: dict[str, str] = {}
            for label, objs in matrix.items():
                exe = root / f"abi_{label.replace('->', '_')}"
                cmd = [self.cc, *[str(o) for o in objs], *link_tail, "-o", str(exe)]
                link = run_cmd(cmd)
                self.assertEqual(link.returncode, 0, f"link failed for {label}:\n{cmd}\n{link.stdout}\n{link.stderr}")
                run = run_cmd([str(exe)])
                self.assertEqual(run.returncode, 0, f"execution failed for {label}:\n{run.stderr}")
                outputs[label] = run.stdout
                self.assertEqual(run.stdout, EXPECTED_ABI_OUTPUT, f"ABI output mismatch for {label}")

            self.assertEqual(len(set(outputs.values())), 1, f"divergent cross-shard outputs: {outputs}")


class TestDriverDebugSplitDwarfGates(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.dwarfdump = find_tool("llvm-dwarfdump")

    def test_backend_toggle_cache_invalidation_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-trios-cache-") as td:
            root = Path(td)
            src = root / "main.kova"
            src.write_text(CROSS_TARGET_SOURCE)
            shared_cache = root / "shared_cache"
            target_flag = "--target=aarch64-unknown-linux-gnu"
            obj_direct = root / "out_direct.o"
            obj_llvm = root / "out_llvm.o"
            obj_override = root / "out_override.o"

            # 1. Direct Native emit (uses explicit supported AArch64 target so the test
            # stays deterministic on Linux x86_64 before W2-A lands).
            r_dir = run_cmd(
                [str(self.kova), "build", "--backend=direct-strict", "--emit-obj", target_flag, str(src), "-o", str(obj_direct), "--global-cache-dir", str(shared_cache)],
                env=base_env(self.kova, shared_cache),
            )
            self.assertEqual(r_dir.returncode, 0, r_dir.stdout + r_dir.stderr)
            self.assertIn("backend=direct-aarch64", r_dir.stderr)

            # 2. Switch to LLVM in the SAME cache directory -> must recompile, not reuse direct `.o`
            r_llvm = run_cmd(
                [str(self.kova), "build", "--backend=llvm", "--emit-obj", target_flag, str(src), "-o", str(obj_llvm), "--global-cache-dir", str(shared_cache)],
                env=base_env(self.kova, shared_cache),
            )
            if r_llvm.returncode and "No available targets are compatible with triple" in r_llvm.stderr:
                self.skipTest("LLVM SDK lacks the AArch64 target")
            self.assertEqual(r_llvm.returncode, 0, r_llvm.stdout + r_llvm.stderr)
            self.assertIn("backend=llvm", r_llvm.stderr)
            self.assertNotEqual(obj_direct.read_bytes(), obj_llvm.read_bytes())

            # 3. Verify explicit CLI `--backend=llvm` overrides `KOVA_DEBUG_BACKEND=direct-strict`
            # using a fresh cache so the driver must genuinely dispatch the backend.
            override_cache = root / "override_cache"
            r_ovr = run_cmd(
                [str(self.kova), "build", "--backend=llvm", "--emit-obj", target_flag, str(src), "-o", str(obj_override), "--global-cache-dir", str(override_cache)],
                env=base_env(self.kova, override_cache, {"KOVA_DEBUG_BACKEND": "direct-strict"}),
            )
            self.assertEqual(r_ovr.returncode, 0, r_ovr.stdout + r_ovr.stderr)
            self.assertIn("backend=llvm", r_ovr.stderr)
            self.assertNotIn("backend=direct-", r_ovr.stderr)
            self.assertEqual(obj_override.read_bytes(), obj_llvm.read_bytes())

            # 4. Verify `KOVA_DEBUG_BACKEND=direct-strict` with no CLI flag selects Direct Native.
            env_cache = root / "env_cache"
            obj_env = root / "out_env.o"
            r_env = run_cmd(
                [str(self.kova), "build", "--emit-obj", target_flag, str(src), "-o", str(obj_env), "--global-cache-dir", str(env_cache)],
                env=base_env(self.kova, env_cache, {"KOVA_DEBUG_BACKEND": "direct-strict"}),
            )
            self.assertEqual(r_env.returncode, 0, r_env.stdout + r_env.stderr)
            self.assertIn("backend=direct-aarch64", r_env.stderr)

    def test_direct_debug_policy_cache_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-trios-dbg-cache-") as td:
            root = Path(td)
            src = root / "main.kova"
            src.write_text(CROSS_TARGET_SOURCE)
            shared_cache = root / "shared_cache"
            target_flag = "--target=arm64-apple-darwin" if is_darwin_arm64() else "--target=aarch64-unknown-linux-gnu"
            obj_on_1 = root / "dbg_on_1.o"
            obj_off = root / "dbg_off.o"
            obj_on_2 = root / "dbg_on_2.o"

            def has_dwarf_debug(obj: Path) -> bool:
                if is_darwin_arm64():
                    ot = run_cmd(["otool", "-l", str(obj)])
                    return "__DWARF" in ot.stdout
                ro = find_tool("llvm-readobj")
                if ro:
                    res = run_cmd([ro, "-S", str(obj)])
                    return "Name: .debug_line" in res.stdout
                return b".debug_line" in obj.read_bytes()

            r1 = run_cmd(
                [str(self.kova), "build", "--backend=direct-strict", "--emit-obj", target_flag, str(src), "-o", str(obj_on_1), "--global-cache-dir", str(shared_cache)],
                env=base_env(self.kova, shared_cache),
            )
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            self.assertIn("backend=direct-aarch64", r1.stderr)
            self.assertTrue(has_dwarf_debug(obj_on_1), "default direct debug build must contain DWARF info")

            # Same cache, strip debug symbols -> must NOT reuse debug-enabled cached object!
            r2 = run_cmd(
                [str(self.kova), "build", "--backend=direct-strict", "--emit-obj", target_flag, "--release-symbols=none", str(src), "-o", str(obj_off), "--global-cache-dir", str(shared_cache)],
                env=base_env(self.kova, shared_cache),
            )
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            self.assertIn("backend=direct-aarch64", r2.stderr)
            self.assertFalse(has_dwarf_debug(obj_off), "--release-symbols=none build must omit DWARF info")
            self.assertNotEqual(obj_on_1.read_bytes(), obj_off.read_bytes())

            # Same cache, back to default debug -> must NOT reuse stripped cached object!
            r3 = run_cmd(
                [str(self.kova), "build", "--backend=direct-strict", "--emit-obj", target_flag, str(src), "-o", str(obj_on_2), "--global-cache-dir", str(shared_cache)],
                env=base_env(self.kova, shared_cache),
            )
            self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
            self.assertTrue(has_dwarf_debug(obj_on_2), "restored default direct debug build must contain DWARF info")
            self.assertEqual(obj_on_1.read_bytes(), obj_on_2.read_bytes())

    @unittest.skipUnless(platform.system() == "Linux", "split-DWARF .dwo default only applies on Linux hosts")
    def test_linux_direct_stays_inline_dwarf5_while_llvm_keeps_split_dwarf(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-trios-split-") as td:
            root = Path(td)
            src = root / "main.kova"
            src.write_text(CROSS_TARGET_SOURCE)
            cache = root / "cache"

            # Default Linux split-DWARF (KOVA_COMPILER_DEV unset): Direct mode must not emit .o.dwo sidecars.
            exe_dir = root / "exe_dir"
            r_dir = run_cmd(
                [str(self.kova), "build", "--backend=direct", "--opt=0", str(src), "-o", str(exe_dir), "--global-cache-dir", str(cache)],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(r_dir.returncode, 0, r_dir.stdout + r_dir.stderr)
            used_direct = "backend=direct-aarch64" in r_dir.stderr or "backend=direct-x86_64" in r_dir.stderr
            used_x64_fallback = "direct-x86_64 fallback" in r_dir.stderr and "backend=llvm" in r_dir.stderr
            if is_linux_arch("aarch64"):
                self.assertIn("backend=direct-aarch64", r_dir.stderr)
            else:
                self.assertTrue(used_direct or used_x64_fallback, f"unexpected Linux direct trace:\n{r_dir.stderr}")
            self.assertEqual(list((cache / "m22-obj").rglob("*.o.dwo")), [], "Direct mode must not emit .o.dwo sidecars")
            if used_direct and self.dwarfdump:
                for obj in (cache / "m22-obj").rglob("*.o"):
                    dl = run_cmd([self.dwarfdump, "--debug-line", str(obj)])
                    self.assertEqual(dl.returncode, 0, dl.stderr)
                    self.assertRegex(dl.stdout, r"version\s*[:=]\s*(?:5|0x0005)\b")

            # Explicit --backend=llvm keeps split-DWARF `.dwo` sidecars on Linux
            exe_llvm = root / "exe_llvm"
            cache_llvm = root / "cache_llvm"
            r_llvm = run_cmd(
                [str(self.kova), "build", "--backend=llvm", "--opt=0", str(src), "-o", str(exe_llvm), "--global-cache-dir", str(cache_llvm)],
                env=base_env(self.kova, cache_llvm),
            )
            self.assertEqual(r_llvm.returncode, 0, r_llvm.stdout + r_llvm.stderr)
            self.assertIn("backend=llvm", r_llvm.stderr)
            dwos = list((cache_llvm / "m22-obj").rglob("*.o.dwo"))
            self.assertGreater(len(dwos), 0, "expected LLVM split-DWARF .dwo sidecars on Linux")

    @unittest.skipUnless(platform.system() == "Linux", "split-DWARF .dwo default only applies on Linux hosts")
    def test_linux_llvm_noop_manifest_split_dwarf_toggle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-trios-noop-sd-") as td:
            root = Path(td)
            src = root / "main.kova"
            src.write_text(CROSS_TARGET_SOURCE)
            cache = root / "cache"
            exe = root / "app"

            # 1. Default split-DWARF on
            r1 = run_cmd(
                [str(self.kova), "build", "--backend=llvm", "--opt=0", str(src), "-o", str(exe), "--global-cache-dir", str(cache)],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            self.assertIn("backend=llvm", r1.stderr)
            self.assertGreater(len(list((cache / "m22-obj").rglob("*.o.dwo"))), 0)

            split_image = exe.read_bytes()

            # 2. Same output & same cache, toggle KOVA_COMPILER_DEV=lean-disk -> must bypass noop fastpath!
            r2 = run_cmd(
                [str(self.kova), "build", "--backend=llvm", "--opt=0", str(src), "-o", str(exe), "--global-cache-dir", str(cache)],
                env=base_env(self.kova, cache, {"KOVA_COMPILER_DEV": "lean-disk"}),
            )
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            self.assertIn("backend=llvm", r2.stderr, f"lean-disk toggle should invalidate noop manifest:\n{r2.stderr}")

            self.assertNotEqual(exe.read_bytes(), split_image)

            # 3. Same output & same cache, toggle back to default split-DWARF -> must bypass noop fastpath!
            r3 = run_cmd(
                [str(self.kova), "build", "--backend=llvm", "--opt=0", str(src), "-o", str(exe), "--global-cache-dir", str(cache)],
                env=base_env(self.kova, cache),
            )
            self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
            # The original split object may still be in the CAS, so a correct
            # relink need not emit another CGU or print a backend trace.
            self.assertEqual(exe.read_bytes(), split_image)


if __name__ == "__main__":
    unittest.main()
