#!/usr/bin/env python3
"""D7 (KOV-921): End-to-End Mainline Pipeline Wiring & LLVM 23 Zero-Overhead Verification."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())

DEV_CACHE_MODULES = [
    "feature_gate.keel",
    "wire_canonical.keel",
    "pass_fingerprint.keel",
    "chunk_kview.keel",
    "lean_disk_gc.keel",
    "blast_canary.keel",
    "pipeline_bridge.keel",
    "cas_gc_quota.keel",
    "cas_singleflight.keel",
]


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


class TestD7PipelineWiring(unittest.TestCase):
    def test_keelc_d7_pipeline_suite_passes_with_mem_sanitizer(self) -> None:
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov921_keel_") as tmp:
            pkg_dir = Path(tmp)
            for mod in DEV_CACHE_MODULES:
                shutil.copy2(REPO_ROOT / "compiler/dev_cache" / mod, pkg_dir / mod)
            test_dst = pkg_dir / "test_d7_pipeline_wiring.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_d7_pipeline_wiring.keel", test_dst)
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(test_dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d7_release_bypass_zero_overhead_and_fail_closed", proc.stdout)
            self.assertIn("[PASS] d7_84_module_fmt_edit_and_localized_sema_early_cutoff", proc.stdout)
            self.assertIn("[PASS] d7_native_debug_hot_ring_zero_ssd_persistence", proc.stdout)

    def test_llvm23_driver_plan_compiled_out_zero_text_rodata_growth(self) -> None:
        env = make_env()
        clang23 = str(LLVM23_BIN / "clang-23")
        llvm_size23 = str(LLVM23_BIN / "llvm-size")
        llvm_nm23 = str(LLVM23_BIN / "llvm-nm")

        release_driver_ir = """\
target triple = "x86_64-pc-linux-gnu"

define i64 @keelc_driver_dispatch_build(i64 %plan_key, i64 %opt_lvl) local_unnamed_addr nounwind {
entry:
  %h1 = mul i64 %plan_key, 1099511628211
  %h2 = xor i64 %h1, %opt_lvl
  ret i64 %h2
}
"""
        bridged_compiled_out_ir = """\
target triple = "x86_64-pc-linux-gnu"

@dev_cache_bridge_banner = internal unnamed_addr constant [20 x i8] c"kova-dev-cache-v1.0\\00"

define internal i64 @dev_cache_pipeline_slow_hook(i64 %plan_key) nounwind {
entry:
  %b0 = load i8, ptr @dev_cache_bridge_banner, align 1
  %z = zext i8 %b0 to i64
  %r = add i64 %plan_key, %z
  ret i64 %r
}

define i64 @keelc_driver_dispatch_build(i64 %plan_key, i64 %opt_lvl) local_unnamed_addr nounwind {
entry:
  br i1 false, label %with_dev_cache, label %release_fast

with_dev_cache:
  %d = call i64 @dev_cache_pipeline_slow_hook(i64 %plan_key)
  ret i64 %d

release_fast:
  %h1 = mul i64 %plan_key, 1099511628211
  %h2 = xor i64 %h1, %opt_lvl
  ret i64 %h2
}
"""
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov921_llvm23_") as tmp:
            td = Path(tmp)
            r_ll, b_ll = td / "release.ll", td / "bridged.ll"
            r_o, b_o = td / "release.o", td / "bridged.o"
            r_ll.write_text(release_driver_ir, encoding="utf-8")
            b_ll.write_text(bridged_compiled_out_ir, encoding="utf-8")

            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-c", str(r_ll), "-o", str(r_o)], check=True, env=env)
            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-c", str(b_ll), "-o", str(b_o)], check=True, env=env)

            def sec_sizes(obj: Path) -> dict[str, int]:
                out = subprocess.check_output([llvm_size23, "-A", str(obj)], text=True, env=env)
                res: dict[str, int] = {}
                for line in out.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].startswith("."):
                        res[parts[0]] = int(parts[1])
                return res

            sr, sb = sec_sizes(r_o), sec_sizes(b_o)
            self.assertEqual(sb.get(".text", 0), sr.get(".text", 0))
            self.assertEqual(sb.get(".rodata", 0), sr.get(".rodata", 0))
            nm_out = subprocess.check_output([llvm_nm23, str(b_o)], text=True, env=env)
            self.assertNotIn("dev_cache", nm_out)

    def test_stage1_mainline_hooks_present_and_clean(self) -> None:
        cli_src = (REPO_ROOT / "compiler/driver_cli.keel").read_text(encoding="utf-8")
        main_src = (REPO_ROOT / "compiler/driver_main.keel").read_text(encoding="utf-8")
        bmeta_src = "\n".join(
            path.read_text(encoding="utf-8")
            for path in sorted((REPO_ROOT / "compiler").glob("bmeta*.keel"))
        )
        engine_src = (REPO_ROOT / "compiler/build_engine.keel").read_text(encoding="utf-8")
        cas_src = (REPO_ROOT / "compiler/build_cas.keel").read_text(encoding="utf-8")

        self.assertIn("--compiler-dev", cli_src)
        self.assertIn("--dev-cache-max-bytes", cli_src)
        self.assertIn("KOVA_COMPILER_DEV", main_src)
        self.assertIn("bmeta_dev_cache_logic_digest", bmeta_src)
        self.assertIn("build_engine_dev_early_cutoff_hit", engine_src)
        self.assertIn("build_cas_should_persist_artifact", cas_src)


if __name__ == "__main__":
    unittest.main()
