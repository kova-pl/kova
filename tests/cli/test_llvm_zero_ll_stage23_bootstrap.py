"""Full self-hosting reproducibility gate, separate from the fast LLVM tests."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

CLI_DIR = str(Path(__file__).resolve().parent)
if CLI_DIR not in sys.path:
    sys.path.insert(0, CLI_DIR)

from test_direct_x86_64_pir_diff import CompilerTest, ROOT
import test_llvm_zero_ll_bootstrap as fast_bootstrap


class LlvmStage23Bootstrap(CompilerTest):
    setUp = fast_bootstrap.LlvmZeroLlBootstrap.setUp
    assert_in_memory = fast_bootstrap.LlvmZeroLlBootstrap.assert_in_memory

    def test_stage_two_and_three_are_byte_identical(self):
        build_dir = Path(os.environ.get("KOVA_BUILD_DIR", self.compiler.parent))
        response = build_dir / "keel_backend_libs.rsp"
        self.assertTrue(response.is_file(), f"missing self-link response file {response}")
        # Annotation provenance follows the compiler executable's enclosing
        # checkout. Keep the two stages alongside the current compiler build.
        scratch = tempfile.TemporaryDirectory(prefix="llvm-bootstrap-", dir=self.compiler.parent)
        self.addCleanup(scratch.cleanup)
        work = Path(scratch.name)
        # Keep both stages partitioned identically without serializing the two
        # full compiler builds into a single LLVM worker. Respect KEEL_CGU_JOBS.
        cgu_count = 8
        # compiler/llvm_ir_lower.kova uses one CGU for Windows COFF coroutine
        # executables so dead-code elimination is safe.
        env = dict(
            self.trace,
            KOVA_NO_CACHE="1",
            KEEL_NO_CACHE="1",
            KOVA_CGU_CACHE="0",
            KEEL_CGU_CACHE="0",
            KOVA_FRONTEND_CACHE="0",
            KEEL_FRONTEND_CACHE="0",
            KOVA_CACHE_ACCEL="0",
            KEEL_CACHE_ACCEL="0",
            KOVA_BACKEND_RSP=str(response),
            KEEL_BACKEND_RSP=str(response),
            KOVA_INSTALLED_ROOT=str(ROOT),
            KEEL_INSTALLED_ROOT=str(ROOT),
            KOVA_SOURCE_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_KEEP_SELF_LINK_ARCHIVE="1",
            KEEL_KEEP_SELF_LINK_ARCHIVE="1",
            KOVA_CGU_COUNT=str(cgu_count),
            KEEL_CGU_COUNT=str(cgu_count),
            KOVA_CGU_MODE="consistent-hash",
            TMPDIR=str(work),
        )
        source = Path("compiler/kova_s1.kova")
        binary = work / ("kova.exe" if os.name == "nt" else "kova")
        intermediate = work / ("stage2.exe" if os.name == "nt" else "stage2")
        archive = work / ("compiler.lib" if os.name == "nt" else "compiler.a")
        cbpir = work / "compiler.cbpir"

        def build(compiler, stage):
            stage_cache = work / f"{stage}-cache"
            stage_env = dict(
                env,
                KOVA_CACHE_DIR=str(stage_cache),
                KEEL_CACHE_DIR=str(stage_cache),
                KOVA_GLOBAL_CACHE_DIR=str(stage_cache),
                KEEL_GLOBAL_CACHE_DIR=str(stage_cache),
                KOVA_NO_CACHE="1",
                KEEL_NO_CACHE="1",
                KOVA_CGU_CACHE="0",
                KEEL_CGU_CACHE="0",
                KOVA_FRONTEND_CACHE="0",
                KEEL_FRONTEND_CACHE="0",
                KOVA_CACHE_ACCEL="0",
                KEEL_CACHE_ACCEL="0",
            )
            log = work / f"{stage}.log"
            with log.open("wb") as output:
                result = subprocess.run(
                    [compiler, "build", source, "--release", "--self-link",
                     f"--keep-obj={archive}", f"--emit-cbpir={cbpir}", "-o", binary],
                    cwd=ROOT, env=stage_env, stdout=output, stderr=subprocess.STDOUT, timeout=900,
                )
            if result.returncode:
                self.fail("\n".join(log.read_text(errors="replace").splitlines()[-80:]))
            digests = {}
            artifacts = [binary, archive]
            if cbpir.is_file():
                artifacts.append(cbpir)
            for artifact in artifacts:
                with artifact.open("rb") as file:
                    digests[artifact.name] = hashlib.file_digest(file, "sha256").hexdigest()
            return digests, log.read_text(errors="replace")

        stage2, stage2_log = build(self.compiler, "stage2")
        shutil.copy2(binary, intermediate)
        stage3, stage3_log = build(intermediate, "stage3")
        # The current zero-LL pipeline may omit the historical per-CGU trace
        # records entirely. When present, retain the old consistency check,
        # while the artifact digests below remain the definitive fixed-point
        # assertion for both stages.
        for stage, log in (("stage2", stage2_log), ("stage3", stage3_log)):
            with self.subTest(stage=stage):
                if "kova llvm input: " in log:
                    expected_cgus = 1 if os.name == "nt" else cgu_count
                    self.assert_in_memory(log, cgus=expected_cgus)
        self.assertEqual(stage2, stage3)



if __name__ == "__main__":
    unittest.main()
