"""E2E & Cross-Target Verification for 0.5.3 Tier B-3 (`053-b3-direct-native-cov-coff`).

Covers:
1. x86-64 Direct Native ELF64 DWARF5 `.debug_line` emission verified with `llvm-dwarfdump --verify`
   and confirming resolved non-zero 1-based source line numbers matching actual source lines.
2. x86-64 Direct Native coverage for `errdefer` (Result + Option), `SLICE_INDEX`, and `SLICE_LEN`
   without falling back to LLVM.
3. Live ARM64 Direct Native execution test for spill-slot reuse / frame compaction, verifying exact
   numerical parity with the LLVM backend and compact stack frame allocation.
4. Executes `tests/wave053/tier_b3/test_tier_b3_units.kova` (COFF COMDAT 1,000x10 linear scaling
   < 500ms + determinism + error guards + ARM64/x64 temp spill-slot reuse unit tests).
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
        Path("/tmp/bld-053-b3/kova"),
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
        Path("/tmp/kova-052-fresh/libkova_rt.a"),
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


class TestTierB3E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.objdump = find_tool("llvm-objdump")
        cls.dwarfdump = find_tool("llvm-dwarfdump")

    def test_unit_suite_coff_scale_and_slot_reuse(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-b3-units-") as td:
            env = base_env(self.kova, Path(td) / "cache")
            res = run_cmd(
                [str(self.kova), "test", str(ROOT / "tests/wave053/tier_b3/test_tier_b3_units.kova"), "--opt=0"],
                env=env,
            )
            self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
            self.assertIn("COFF_COMDAT_1000x10_MS=", res.stdout + res.stderr)
            self.assertIn("PASS: tier_b3_units", res.stdout + res.stderr)

    def test_x64_elf64_dwarf5_debug_line_verify(self) -> None:
        if not self.dwarfdump:
            self.skipTest("llvm-dwarfdump not available")
        src_text = """package main

fn add_scaled(a: i64, b: i64) -> i64 {
    let x = a * 3
    let y = b + 7
    let z = x + y
    return z
}

fn main() -> i32 {
    let out = add_scaled(10, 4)
    if out == 41 {
        return 0
    }
    return 1
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-b3-x64-dwarf-") as td:
            tdir = Path(td)
            src = tdir / "line_info.kova"
            obj = tdir / "line_info.o"
            src.write_text(src_text, encoding="utf-8")
            env = base_env(self.kova, tdir / "cache")
            res = run_cmd(
                [
                    str(self.kova),
                    "build",
                    "--backend=direct",
                    "--opt=0",
                    "--emit-obj",
                    "--target=x86_64-unknown-linux-gnu",
                    str(src),
                    "-o",
                    str(obj),
                    "--global-cache-dir",
                    str(tdir / "cache"),
                ],
                env=env,
            )
            self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
            trace = res.stdout + res.stderr
            self.assertIn("pkg=main backend=direct-x86_64", trace, f"expected direct-x86_64 trace for main:\n{trace}")
            self.assertTrue(obj.exists(), "expected emitted ELF64 object")

            dwarf_obj = obj
            for cand in sorted((tdir / "cache" / "m22-obj").rglob("*.o")):
                nm = run_cmd([self.dwarfdump, "--debug-info", str(cand)])
                if "add_scaled" in nm.stdout:
                    dwarf_obj = cand
                    break

            ver = run_cmd([self.dwarfdump, "--verify", str(dwarf_obj)])
            self.assertEqual(ver.returncode, 0, f"llvm-dwarfdump --verify failed:\n{ver.stdout}\n{ver.stderr}")

            lines_out = run_cmd([self.dwarfdump, "--debug-line", str(dwarf_obj)])
            self.assertEqual(lines_out.returncode, 0, f"llvm-dwarfdump --debug-line failed:\n{lines_out.stderr}")
            self.assertIn('name: "line_info.kova"', lines_out.stdout)
            info_out = run_cmd([self.dwarfdump, "--debug-info", str(dwarf_obj)])
            self.assertEqual(info_out.returncode, 0, info_out.stderr)
            self.assertIn("kova_fn_main__add_scaled", info_out.stdout)
            self.assertIn("kova_fn_main", info_out.stdout)
            rows = [
                (int(m.group(1), 16), int(m.group(2)))
                for m in re.finditer(r"^\s*0x([0-9a-fA-F]+)\s+(\d+)\s+\d+\s+\d+", lines_out.stdout, re.MULTILINE)
                if int(m.group(2)) > 0
            ]
            line_set = {ln for _, ln in rows}
            # Expect exact resolved 1-based source lines from add_scaled (lines 3..7)
            # and main (lines 10..15) — NOT uniform token-index misresolution.
            self.assertGreaterEqual(
                len(line_set),
                5,
                f"expected >= 5 distinct resolved source line numbers in .debug_line, got {sorted(line_set)}\n{lines_out.stdout}",
            )
            self.assertTrue(
                {3, 4, 5, 6, 7}.intersection(line_set) and len({4, 5, 6, 7}.intersection(line_set)) >= 2,
                f"expected distinct add_scaled lines (4..7) in .debug_line, got {sorted(line_set)}",
            )
            self.assertTrue(
                len({10, 11, 12, 13, 14, 15}.intersection(line_set)) >= 2,
                f"expected distinct main lines (10..15) in .debug_line, got {sorted(line_set)}",
            )
            pcs = [pc for pc, _ in rows]
            self.assertEqual(pcs, sorted(pcs), f".debug_line PCs must be non-decreasing: {pcs}")
            self.assertGreaterEqual(len(set(pcs)), 8, f"expected >= 8 distinct PCs in .debug_line: {pcs}")

    def test_x64_direct_coverage_errdefer_and_slice(self) -> None:
        src_text = """package main

extern "C" fn mark_cleanup(code: i64)

fn res_multi_errdefer(flag: i64) -> Result[i64, i64] {
    errdefer {
        mark_cleanup(1)
    }
    if flag == 0 {
        return Err(7)
    }
    if flag == 1 {
        return Err(9)
    }
    return Ok(flag * 2)
}

fn opt_with_errdefer(flag: i64, acc_in: i64) -> Option[i64] {
    let mut x = acc_in
    errdefer {
        x = x + 10
    }
    if flag == 0 {
        return None
    }
    return Some(flag + 1 + x)
}

pub fn slice_len_direct(s: []i64) -> i64 {
    return s.len()
}

pub fn slice_index_direct(s: []i64, idx: i64) -> i64 {
    return s[idx]
}

pub fn slice_set_ptr_elem(s: []mut *mut i64, idx: i64, v: *mut i64) {
    s[idx] = v
}

fn main() -> i32 {
    let _ = res_multi_errdefer(0)
    let _ = res_multi_errdefer(1)
    let _ = res_multi_errdefer(5)
    let _ = opt_with_errdefer(0, 3)
    let _ = opt_with_errdefer(5, 4)
    return 0
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-b3-x64-cov-") as td:
            tdir = Path(td)
            src = tdir / "cov.kova"
            obj = tdir / "cov.o"
            src.write_text(src_text, encoding="utf-8")
            env = base_env(self.kova, tdir / "cache")
            res = run_cmd(
                [
                    str(self.kova),
                    "build",
                    "--backend=direct",
                    "--opt=0",
                    "--emit-obj",
                    "--target=x86_64-unknown-linux-gnu",
                    str(src),
                    "-o",
                    str(obj),
                    "--global-cache-dir",
                    str(tdir / "cache"),
                ],
                env=env,
            )
            self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
            trace = res.stdout + res.stderr
            self.assertIn("pkg=main backend=direct-x86_64", trace, f"expected direct-x86_64 trace for main:\n{trace}")
            self.assertNotIn("errdefer", trace.lower(), f"x64 fell back on errdefer:\n{trace}")
            self.assertNotIn("slice_index", trace.lower(), f"x64 fell back on SLICE_INDEX:\n{trace}")
            self.assertTrue(obj.exists() and obj.stat().st_size > 0)
            cov_obj = obj
            for cand in sorted((tdir / "cache" / "m22-obj").rglob("*.o")):
                nm = run_cmd([self.dwarfdump, "--debug-info", str(cand)])
                if "slice_set_ptr_elem" in nm.stdout:
                    cov_obj = cand
                    break
            if self.dwarfdump:
                ver = run_cmd([self.dwarfdump, "--verify", str(cov_obj)])
                self.assertEqual(ver.returncode, 0, f"llvm-dwarfdump --verify failed:\n{ver.stdout}\n{ver.stderr}")
            if self.objdump:
                dis = run_cmd([self.objdump, "-d", "-r", str(cov_obj)])
                self.assertEqual(dis.returncode, 0, dis.stderr)
                # P1 regression check: BOTH error-return paths in res_multi_errdefer must emit mark_cleanup!
                m_errd = re.search(r"<kova_fn_main__res_multi_errdefer>:(.*?)(?=\n[0-9a-f]+ <|\Z)", dis.stdout, re.DOTALL)
                self.assertIsNotNone(m_errd, f"res_multi_errdefer not found in objdump:\n{dis.stdout}")
                cleanup_calls = re.findall(r"R_X86_64_(?:PLT32|PC32)\s+mark_cleanup", m_errd.group(1))
                self.assertGreaterEqual(
                    len(cleanup_calls),
                    2,
                    f"expected >= 2 errdefer mark_cleanup calls (one per return path), got {len(cleanup_calls)}:\n{m_errd.group(1)}",
                )
                # P0 regression check: slice_set_ptr_elem must compute element address (imul/shl + add)
                # and store pointer v into s[idx] rather than loading s[idx] as the store target.
                m_set = re.search(r"<kova_fn_main__slice_set_ptr_elem>:(.*?)(?=\n[0-9a-f]+ <|\Z)", dis.stdout, re.DOTALL)
                self.assertIsNotNone(m_set, f"slice_set_ptr_elem not found in objdump:\n{dis.stdout}")
                set_body = m_set.group(1)
                self.assertRegex(
                    set_body,
                    r"imulq",
                    f"slice_set_ptr_elem must scale index by element size:\n{set_body}",
                )
                self.assertRegex(
                    set_body,
                    r"addq\s+%rcx,\s*%rax",
                    f"slice_set_ptr_elem must add scaled offset to slice data ptr:\n{set_body}",
                )
                self.assertNotRegex(
                    set_body,
                    r"movq\s+\(%r[a-z0-9]+\),\s*%rax\s*\n\s*movq\s+%rax,\s*-[0-9x]+\(%rbp\)",
                    f"slice_set_ptr_elem must NOT dereference element pointer as store target:\n{set_body}",
                )

    @unittest.skipUnless(is_darwin_arm64(), "requires native macOS ARM64 host")
    def test_arm64_live_spill_slot_reuse_and_parity(self) -> None:
        # Construct two functions: 1 sequential match vs 16 sequential matches.
        # With spill-slot reuse on ARM64 `sel_slot`, adding 15 more sequential switches
        # must NOT inflate the frame by 15 * 8 = 120 bytes!
        switch_blocks = []
        for i in range(16):
            switch_blocks.append(
                f"""    match x + {i} {{
        0 => {{ acc = acc + {i + 1} }},
        1 => {{ acc = acc + {i + 2} }},
        _ => {{ acc = acc + {i + 3} }},
    }}"""
            )
        src_text = """package main

fn one_switch(x: i64) -> i64 {
    let mut acc: i64 = 0
    match x + 0 {
        0 => { acc = acc + 1 },
        1 => { acc = acc + 2 },
        _ => { acc = acc + 3 },
    }
    return acc
}

fn many_switches(x: i64) -> i64 {
    let mut acc: i64 = 0
""" + "\n".join(switch_blocks) + """
    return acc
}

fn str_ops(a: String, b: String) -> i64 {
    let mut score: i64 = 0
    if a == b { score = score + 1 }
    if (a + "x") == (b + "x") { score = score + 2 }
    if (a + "y") == (b + "y") { score = score + 4 }
    if (a + "z") == (b + "z") { score = score + 8 }
    return score
}

fn main() -> i32 {
    let r1 = one_switch(1)
    let r2 = many_switches(1)
    let r3 = str_ops("alpha", "alpha")
    let r4 = many_switches(0)
    println(r1 * 10000 + r2 * 100 + r3 * 10 + r4)
    return 0
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-b3-arm64-reuse-") as td:
            tdir = Path(td)
            src = tdir / "reuse.kova"
            src.write_text(src_text, encoding="utf-8")

            obj_dn = tdir / "reuse_dn.o"
            bin_dn = tdir / "reuse_dn"
            bin_llvm = tdir / "reuse_llvm"

            env_dn = base_env(self.kova, tdir / "cache_dn")
            r_obj = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct", "--opt=0",
                    "--emit-obj", str(src), "-o", str(obj_dn),
                    "--global-cache-dir", str(tdir / "cache_dn"),
                ],
                env=env_dn,
            )
            self.assertEqual(r_obj.returncode, 0, f"DN obj build failed:\n{r_obj.stdout}\n{r_obj.stderr}")
            self.assertIn("pkg=main backend=direct-aarch64", r_obj.stdout + r_obj.stderr)

            r_dn = run_cmd(
                [
                    str(self.kova), "build", "--backend=direct", "--opt=0",
                    str(src), "-o", str(bin_dn),
                    "--global-cache-dir", str(tdir / "cache_dn"),
                ],
                env=env_dn,
            )
            self.assertEqual(r_dn.returncode, 0, f"DN bin build failed:\n{r_dn.stdout}\n{r_dn.stderr}")

            env_llvm = base_env(self.kova, tdir / "cache_llvm")
            r_ll = run_cmd(
                [
                    str(self.kova), "build", "--backend=llvm", "--opt=0",
                    str(src), "-o", str(bin_llvm),
                    "--global-cache-dir", str(tdir / "cache_llvm"),
                ],
                env=env_llvm,
            )
            self.assertEqual(r_ll.returncode, 0, f"LLVM bin build failed:\n{r_ll.stdout}\n{r_ll.stderr}")

            out_dn = run_cmd([str(bin_dn)])
            out_ll = run_cmd([str(bin_llvm)])
            self.assertEqual(out_dn.returncode, 0, out_dn.stderr)
            self.assertEqual(out_ll.returncode, 0, out_ll.stderr)
            self.assertEqual(out_dn.stdout, out_ll.stdout, "Direct Native output must match LLVM")

            if self.objdump:
                dis_obj = obj_dn
                for cand in sorted((tdir / "cache_dn" / "m22-obj").rglob("*.o")):
                    d = run_cmd([self.objdump, "-t", str(cand)])
                    if "many_switches" in d.stdout and "one_switch" in d.stdout:
                        dis_obj = cand
                        break
                dis = run_cmd([self.objdump, "-d", str(dis_obj)])
                self.assertEqual(dis.returncode, 0, dis.stderr)

                def frame_size(sym_frag: str) -> int:
                    m = re.search(rf"<[^>]*{re.escape(sym_frag)}[^>]*>:(.*?)(?=\n[0-9a-f]+ <|\Z)", dis.stdout, re.DOTALL)
                    self.assertIsNotNone(m, f"symbol matching {sym_frag} not found in objdump")
                    sm = re.search(r"sub\s+sp,\s+sp,\s+#0x([0-9a-fA-F]+)|sub\s+sp,\s+sp,\s+#(\d+)", m.group(1))
                    self.assertIsNotNone(sm, f"sub sp not found in {sym_frag}:\n{m.group(1)[:400]}")
                    return int(sm.group(1), 16) if sm.group(1) else int(sm.group(2))

                f_one = frame_size("one_switch")
                f_many = frame_size("many_switches")
                # Without reuse, 15 extra switches add >= 120 bytes (16B-aligned delta >= 128B).
                # With reuse, all 16 switch selectors share a single 8B slot!
                self.assertLessEqual(
                    f_many - f_one,
                    32,
                    f"expected compact frame delta for 16 sequential switches: one={f_one}B, many={f_many}B",
                )


if __name__ == "__main__":
    unittest.main()
