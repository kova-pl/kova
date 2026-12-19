"""Full self-hosting reproducibility gate, separate from the fast LLVM tests."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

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
        expected_cgus = 1 if os.name == "nt" else cgu_count
        env = dict(
            self.trace, KEEL_BACKEND_RSP=str(response), KEEL_INSTALLED_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"), KEEL_KEEP_SELF_LINK_ARCHIVE="1",
            KEEL_CGU_COUNT=str(cgu_count), KEEL_CGU_MODE="consistent-hash", TMPDIR=str(work),
        )
        source = Path("compiler/kova_s1.kova")
        binary = work / ("kova.exe" if os.name == "nt" else "kova")
        intermediate = work / ("stage2.exe" if os.name == "nt" else "stage2")
        archive = work / "compiler.a"
        kir = work / "compiler.kir"

        def build(compiler, stage):
            log = work / f"{stage}.log"
            with log.open("wb") as output:
                result = subprocess.run(
                    [compiler, "build", source, "--release", "--self-link",
                     f"--keep-obj={archive}", f"--emit-kir={kir}", "-o", binary],
                    cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT, timeout=900,
                )
            if result.returncode:
                self.fail("\n".join(log.read_text(errors="replace").splitlines()[-80:]))
            digests = {}
            for artifact in (binary, archive, kir):
                with artifact.open("rb") as file:
                    digests[artifact.name] = hashlib.file_digest(file, "sha256").hexdigest()
            return digests, log.read_text(errors="replace")

        stage2, stage2_log = build(self.compiler, "stage2")
        shutil.copy2(binary, intermediate)
        stage3, stage3_log = build(intermediate, "stage3")
        for stage, log in (("stage2", stage2_log), ("stage3", stage3_log)):
            with self.subTest(stage=stage):
                self.assert_in_memory(log, cgus=expected_cgus)
        self.assertEqual(stage2, stage3)



if __name__ == "__main__":
    unittest.main()
