#!/usr/bin/env python3
"""C2 (KOV-929): Real Pure-Kovar -> LLVM 23 (`opt-23`, `clang-23 -x ir`, `llvm-profdata-23`, `llvm-cov-23`) E2E Test.

Compiles and runs a pure-Kovar generator program that invokes `compiler/coverage/llvm23_instrprof_covmap.keel`
to emit a complete LLVM 23 IR module (with `__llvm_covfun`, `__llvm_covmap`, `@llvm.instrprof.increment`,
and zero-C runtime counter dumper), executes the instrumented native binary on the host, merges via
`llvm-profdata-23`, and verifies `llvm-cov-23 show --show-branches=count` + `llvm-cov-23 export --format=lcov`.
"""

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
TARGET_TRIPLE = subprocess.check_output([str(LLVM23_BIN / "clang-23"), "-dumpmachine"], text=True).strip()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestC2Llvm23InstrProfE2E(unittest.TestCase):
    def test_keelc_sanitize_mem_unit_suite(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "coverage"
            pkg.mkdir()
            for name in ("region_contract.keel", "llvm23_instrprof_covmap.keel"):
                shutil.copy2(REPO_ROOT / "compiler" / "coverage" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests" / "coverage" / "test_c2_llvm23_instrprof.keel", pkg / "test_c2_llvm23_instrprof.keel")

            env = os.environ.copy()
            env["TMPDIR"] = str(EXEC_TMP_ROOT)
            res = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_c2_llvm23_instrprof.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"C2 unit suite failed:\n{res.stdout}\n{res.stderr}")

    def test_pure_kovar_emitted_covmap_v7_and_real_llvm23_execution(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            tmp_path = Path(tmp)
            src_keel = tmp_path / "sample_target.keel"
            src_keel.write_text(
                "fn classify(x: i64) -> i64 {\n"
                "    if x > 0 {\n"
                "        return 10\n"
                "    } else {\n"
                "        return 20\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )

            # Build a pure-Kovar CLI binary that invokes C1 + C2 to emit the exact LLVM 23 IR!
            gen_dir = tmp_path / "gen_pkg"
            gen_dir.mkdir()
            for name in ("region_contract.keel", "llvm23_instrprof_covmap.keel"):
                shutil.copy2(REPO_ROOT / "compiler" / "coverage" / name, gen_dir / name)

            escaped_src = str(src_keel)
            (gen_dir / "main.keel").write_text(
                f"""package coverage

import region_contract
import llvm23_instrprof_covmap
import std.collections.{{Vec}}

pub fn main() -> i32 {{
    let files = Vec[String].new()
    files.push("{escaped_src}")
    let covmap = cov_encode_covmap_filenames(files)

    let p0 = cov_fn_begin(0, 1, 1, 7, 2)
    let (p1, _tc, _fc) = cov_emit_if_else(
        p0, cov_counter_ref(0),
        2, 8, 2, 13,
        2, 14, 4, 6,
        true, 4, 12, 6, 6
    )
    let plan = cov_finalize_fn_plan(p1)
    let fhash = plan.structural_func_hash

    let vfiles = Vec[i64].new()
    vfiles.push(0)
    let rec = cov_build_covfun_record("keel_fn_classify", covmap.filenames_ref, vfiles, plan)
    let recs = Vec[EncodedCovFunRecord].new()
    recs.push(rec)

    let globals_ir = cov_emit_llvm23_coverage_globals_ir("{TARGET_TRIPLE}", covmap, recs)
    let inc0 = cov_emit_instrprof_increment_ir("keel_fn_classify", fhash, 2, 0)
    let inc1 = cov_emit_instrprof_increment_ir("keel_fn_classify", fhash, 2, 1)

    println(globals_ir)
    println("define i64 @keel_fn_classify(i64 %x) {{")
    println("entry:")
    println(inc0)
    println("  %cmp = icmp sgt i64 %x, 0")
    println("  br i1 %cmp, label %then, label %else")
    println("then:")
    println(inc1)
    println("  ret i64 10")
    println("else:")
    println("  ret i64 20")
    println("}}")
    println(f"; FHASH={{fhash}}")

    let rec_back = recs.index_get(0)
    cov_destroy_covfun_record(rec_back)
    recs.destroy()
    vfiles.destroy()
    cov_destroy_fn_plan(plan)
    cov_destroy_covmap_bundle(covmap)
    files.destroy()
    return 0
}}
""",
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["TMPDIR"] = str(EXEC_TMP_ROOT)
            gen_bin = tmp_path / "cov_ir_gen"
            b_res = subprocess.run(
                [str(KEELC_BIN), "build", str(gen_dir / "main.keel"), "-o", str(gen_bin)],
                cwd=gen_dir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(b_res.returncode, 0, f"Generator build failed:\n{b_res.stdout}\n{b_res.stderr}")

            emitted = subprocess.run([str(gen_bin)], capture_output=True, text=True, check=True).stdout
            fhash_line = [ln for ln in emitted.splitlines() if ln.startswith("; FHASH=")][0]
            fhash = int(fhash_line.split("=", 1)[1])

            # Append pure LLVM IR harness (0 lines of C/C++!) that executes `keel_fn_classify` 10 times
            # (7 positive, 3 non-positive) and dumps the real hardware `__llvm_prf_cnts` counters to stdout!
            counter_start = (
                r'@"section$start$__DATA$__llvm_prf_cnts"'
                if "-apple-" in TARGET_TRIPLE else "@__start___llvm_prf_cnts"
            )
            harness_ir = f"""
@.fmt_ptxt = private unnamed_addr constant [82 x i8] c"keel_fn_classify\\0A# Func Hash:\\0A%lld\\0A# Num Counters:\\0A2\\0A# Counter Values:\\0A%lld\\0A%lld\\0A\\00"
{counter_start} = external global [2 x i64]
declare i32 @printf(ptr, ...)

define i32 @main() {{
entry:
  %_1 = call i64 @keel_fn_classify(i64 5)
  %_2 = call i64 @keel_fn_classify(i64 9)
  %_3 = call i64 @keel_fn_classify(i64 -1)
  %_4 = call i64 @keel_fn_classify(i64 3)
  %_5 = call i64 @keel_fn_classify(i64 0)
  %_6 = call i64 @keel_fn_classify(i64 11)
  %_7 = call i64 @keel_fn_classify(i64 42)
  %_8 = call i64 @keel_fn_classify(i64 -7)
  %_9 = call i64 @keel_fn_classify(i64 8)
  %_10 = call i64 @keel_fn_classify(i64 1)
  %c0 = load i64, ptr {counter_start}, align 8
  %p1 = getelementptr inbounds [2 x i64], ptr {counter_start}, i64 0, i64 1
  %c1 = load i64, ptr %p1, align 8
  %_p = call i32 (ptr, ...) @printf(ptr @.fmt_ptxt, i64 {fhash}, i64 %c0, i64 %c1)
  ret i32 0
}}
"""
            full_ll = tmp_path / "instrumented.ll"
            opt_ll = tmp_path / "instrumented.opt.ll"
            exe_bin = tmp_path / "instrumented_exe"
            ptxt = tmp_path / "run.proftext"
            pdata = tmp_path / "run.profdata"

            full_ll.write_text(emitted + "\n" + harness_ir, encoding="utf-8")
            subprocess.run([str(LLVM23_BIN / "opt"), "-passes=instrprof", "-S", str(full_ll), "-o", str(opt_ll)], check=True)
            subprocess.run([str(LLVM23_BIN / "clang-23"), "-x", "ir", str(opt_ll), "-o", str(exe_bin)], check=True)

            # Execute instrumented native binary -> captures real hardware counters from `__llvm_prf_cnts`!
            proftext_out = subprocess.run([str(exe_bin)], capture_output=True, text=True, check=True).stdout
            ptxt.write_text(proftext_out, encoding="utf-8")

            subprocess.run([str(LLVM23_BIN / "llvm-profdata"), "merge", str(ptxt), "-o", str(pdata)], check=True)
            lcov = subprocess.run(
                [str(LLVM23_BIN / "llvm-cov"), "export", "--format=lcov", str(exe_bin), f"-instr-profile={pdata}"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout

            self.assertIn("FN:1,keel_fn_classify", lcov)
            self.assertIn("FNDA:10,keel_fn_classify", lcov)
            self.assertIn("DA:3,7", lcov)
            self.assertIn("DA:5,3", lcov)
            self.assertIn("BRDA:2,0,0,7", lcov)
            self.assertIn("BRDA:2,0,1,3", lcov)
            self.assertIn("BRF:2", lcov)
            self.assertIn("BRH:2", lcov)


if __name__ == "__main__":
    unittest.main()
