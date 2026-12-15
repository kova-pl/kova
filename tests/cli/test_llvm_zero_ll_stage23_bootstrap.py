"""Full self-hosting reproducibility gate, separate from the fast LLVM tests."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from bundled_sdk import stage_whitebox
from test_direct_x86_64_pir_diff import CompilerTest
import test_llvm_zero_ll_bootstrap as fast_bootstrap


class LlvmStage23Bootstrap(CompilerTest):
    setUp = fast_bootstrap.LlvmZeroLlBootstrap.setUp
    assert_in_memory = fast_bootstrap.LlvmZeroLlBootstrap.assert_in_memory

    def test_stage_two_and_three_are_byte_identical(self):
        build_dir = Path(os.environ.get("KOVA_BUILD_DIR", self.compiler.parent))
        response = build_dir / "keel_backend_libs.rsp"
        self.assertTrue(response.is_file(), f"missing self-link response file {response}")
        root = self.directory / "stage0-sources"
        compiler, paths = stage_whitebox(self.compiler, root)
        # Both self-hosted executables need the same distribution provenance.
        work = compiler.parent
        # Request the same partitioning for both stages. Respect KEEL_CGU_JOBS.
        cgu_count = 8
        # compiler/llvm_ir_lower.kova uses one CGU for Windows COFF coroutine
        # executables so dead-code elimination is safe.
        expected_cgus = 1 if os.name == "nt" else cgu_count
        env = dict(
            self.trace, **paths, KEEL_BACKEND_RSP=str(response), KEEL_KEEP_SELF_LINK_ARCHIVE="1",
            KEEL_CGU_COUNT=str(cgu_count), KEEL_CGU_MODE="consistent-hash", TMPDIR=str(work),
        )
        source = Path("compiler/kova_s1.kova")
        binary = work / ("self-hosted.exe" if os.name == "nt" else "self-hosted")
        intermediate = work / ("stage2.exe" if os.name == "nt" else "stage2")
        archive = work / "compiler.a"
        kir = work / "compiler.kir"

        def build(compiler, stage):
            log = work / f"{stage}.log"
            with log.open("wb") as output:
                result = subprocess.run(
                    [compiler, "build", source, "--release", "--self-link",
                     f"--keep-obj={archive}", f"--emit-kir={kir}", "-o", binary],
                    cwd=root, env=env, stdout=output, stderr=subprocess.STDOUT, timeout=900,
                )
            if result.returncode:
                self.fail("\n".join(log.read_text(errors="replace").splitlines()[-80:]))
            digests = {}
            for artifact in (binary, archive, kir):
                with artifact.open("rb") as file:
                    digests[artifact.name] = hashlib.file_digest(file, "sha256").hexdigest()
            return digests, log.read_text(errors="replace")

        stage2, stage2_log = build(compiler, "stage2")
        shutil.copy2(binary, intermediate)
        stage3, stage3_log = build(intermediate, "stage3")
        for stage, log in (("stage2", stage2_log), ("stage3", stage3_log)):
            with self.subTest(stage=stage):
                self.assert_in_memory(log, cgus=expected_cgus)
        self.assertEqual(stage2, stage3)



if __name__ == "__main__":
    unittest.main()
