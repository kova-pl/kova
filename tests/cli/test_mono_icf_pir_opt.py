#!/usr/bin/env python3
"""Regression tests for cross-package shared monomorphization, MergeFunctions/ICF, and PIR pre-folding."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def find_compiler() -> Path:
    for key in ("KEEL_BIN", "KOVAR_BIN", "KOVA_BIN"):
        val = os.environ.get(key)
        if val and Path(val).is_file():
            return Path(val).resolve()
    for cand in (
        ROOT / "build/linux-x64-release/stage1-bin/kova",
        ROOT / "build/kova",
        Path("/content/tools/bin/kova"),
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise FileNotFoundError("No executable kova compiler found")


class TestMonoIcfPirOpt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler = find_compiler()

    def _base_env(self, cache_dir: Path, **extra) -> dict:
        cache_dir.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
        rsp = self.compiler.parent / "keel_backend_libs.rsp"
        if rsp.is_file():
            env["KEEL_BACKEND_RSP"] = str(rsp)
        sysroot = Path("/content/tools/kova-toolchain-sdk-linux-x86_64/sysroot/lib")
        if sysroot.is_dir():
            env["KOVA_STATIC_TOOLCHAIN_SYSROOT"] = str(sysroot)
        env["KOVA_ZERO_KIR"] = "1"
        env["KOVA_ZERO_KIR_TRACE"] = "1"
        env["KEEL_CACHE_DIR"] = str(cache_dir)
        env["KOVA_CACHE_DIR"] = str(cache_dir)
        env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
        env["KOVA_CACHE_GC_INTERVAL_SECONDS"] = "disabled"
        env.update(extra)
        return env

    def test_cross_package_share_generics_and_sibling_cas_reuse(self):
        with tempfile.TemporaryDirectory(prefix="kova-share-mono-") as tmp:
            ws = Path(tmp)
            cache = ws / "cas"
            (ws / "mod.kova").write_text('Mod {\n    name: "acme_app",\n}\n', encoding="utf-8")
            (ws / "corelib").mkdir()
            (ws / "corelib/lib.kova").write_text(
                "package corelib\n"
                "fn priv_bias(x: i64) -> i64 { return x + 7 }\n"
                "pub fn mix_val[T](v: i64, _tag: T) -> i64 {\n"
                "    let folded = (10 + 32) * 1 + 0\n"
                "    if true { return priv_bias(v) + folded } else { return 0 }\n"
                "}\n"
                "pub fn warm_i64(x: i64) -> i64 { return mix_val[i64](x, 1) }\n",
                encoding="utf-8",
            )
            (ws / "left").mkdir()
            (ws / "left/left.kova").write_text(
                "package left\n"
                "import corelib\n"
                "pub fn run_left(x: i64) -> i64 {\n"
                "    return corelib.mix_val[i64](x, 2) + corelib.mix_val[bool](x, true)\n"
                "}\n",
                encoding="utf-8",
            )
            (ws / "right").mkdir()
            (ws / "right/right.kova").write_text(
                "package right\n"
                "import corelib\n"
                "pub fn run_right(x: i64) -> i64 {\n"
                "    return corelib.mix_val[bool](x, false)\n"
                "}\n",
                encoding="utf-8",
            )
            (ws / "main.kova").write_text(
                "package main\n"
                "import corelib\n"
                "import left\n"
                "import right\n"
                "fn unwrap_fast(x: i64) -> Result[i64, String] {\n"
                "    let a = Ok(x)?\n"
                "    let b = Some(a) ?? 0\n"
                "    let c = None ?? 5\n"
                "    return Ok(b + c)\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let v = corelib.warm_i64(1) + left.run_left(2) + right.run_right(3)\n"
                "    let u = unwrap_fast(v) catch { return 99 }\n"
                "    if u == 209 { return 0 }\n"
                "    return 1\n"
                "}\n",
                encoding="utf-8",
            )
            exe = ws / "app"
            res = subprocess.run(
                [str(self.compiler), "build", str(ws / "main.kova"), "-o", str(exe), "--opt=2",
                 f"--global-cache-dir={cache}"],
                env=self._base_env(cache),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            run_res = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run_res.returncode, 0)

            # Verify package-independent m22-mono CAS directory holds shared weak_odr mono objects
            mono_dir = cache / "m22-mono"
            self.assertTrue(mono_dir.is_dir(), f"expected {mono_dir} to exist")
            mono_objs = list(mono_dir.rglob("*.o"))
            self.assertGreaterEqual(len(mono_objs), 2, "expected shared mono .o objects for [i64] and [bool]")
            print(f"[METRIC] shared_mono_objs={len(mono_objs)} trace={res.stderr.strip()}", flush=True)

    def test_merge_functions_and_safe_icf_size_reduction(self):
        with tempfile.TemporaryDirectory(prefix="kova-icf-") as tmp:
            ws = Path(tmp)
            cache_on = ws / "cas_on"
            cache_off = ws / "cas_off"
            (ws / "mod.kova").write_text(
                'Mod {\n    name: "acme_icf",\n    allow_unsafe: ["ffi", "mem"],\n}\n',
                encoding="utf-8",
            )
            (ws / "workers").mkdir()
            fns = []
            calls = []
            for idx in range(64):
                fns.append(
                    f"pub fn dup_worker_{idx}(x: i64, y: i64) -> i64 {{\n"
                    f"    let mut acc = (x ^ y) & 65535\n"
                    f"    let mut b = (x + 17) & 32767\n"
                    f"    let mut i: i64 = 0\n"
                    f"    while i < 24 {{\n"
                    f"        acc = (((acc & 65535) * 131) + i) ^ (acc >> 3)\n"
                    f"        b = (((b & 32767) * 73) + (acc & 1023)) ^ (b >> 2)\n"
                    f"        acc = (acc ^ b) & 1048575\n"
                    f"        i += 1\n"
                    f"    }}\n"
                    f"    return acc + (b & 4095)\n"
                    f"}}\n"
                )
                calls.append(f"workers.dup_worker_{idx}(seed, {idx + 1})")
            (ws / "workers/w.kova").write_text("package workers\n" + "".join(fns), encoding="utf-8")
            src_path = ws / "main.kova"
            src_path.write_text(
                'package main\n'
                'import workers\n'
                'extern "C" fn keel_rt_host_cpu_count() -> i64\n'
                'fn main() -> i64 {\n'
                '    let seed = unsafe(ffi) { keel_rt_host_cpu_count() } + 7\n'
                '    let s = ' + " + ".join(calls) + '\n'
                '    return if s != 0 { 0 } else { 1 }\n'
                '}\n',
                encoding="utf-8",
            )

            exe_opt = ws / "icf_on"
            exe_no_opt = ws / "icf_off"
            r_on = subprocess.run(
                [str(self.compiler), "build", str(src_path), "-o", str(exe_opt), "--opt=2",
                 f"--global-cache-dir={cache_on}"],
                env=self._base_env(cache_on),
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r_on.returncode, 0, r_on.stderr)
            r_off = subprocess.run(
                [str(self.compiler), "build", str(src_path), "-o", str(exe_no_opt), "--opt=2",
                 f"--global-cache-dir={cache_off}"],
                env=self._base_env(cache_off, KOVA_NO_ICF="1", KOVA_NO_MERGE_FUNCTIONS="1"),
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r_off.returncode, 0, r_off.stderr)
            self.assertEqual(subprocess.run([str(exe_opt)], timeout=30).returncode, 0)
            self.assertEqual(subprocess.run([str(exe_no_opt)], timeout=30).returncode, 0)
            sz_on = exe_opt.stat().st_size
            sz_off = exe_no_opt.stat().st_size
            print(f"[METRIC] icf_on_bytes={sz_on} icf_off_bytes={sz_off} saved_bytes={sz_off - sz_on}", flush=True)
            self.assertLess(sz_on, sz_off,
                            "MergeFunctions + --icf=safe must shrink cross-object duplicate-function release binary")


if __name__ == "__main__":
    unittest.main()
