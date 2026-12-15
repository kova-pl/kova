"""Stage a private distribution for compiler-only source tests."""
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.migrated_l3.compiler_sidecar import stage_distribution_compiler
from tests.stage_stage1_test_harness import stage_fixture, stage_whitebox


def stage_sdk(compiler, directory):
    root = Path(__file__).resolve().parents[2]
    distribution = directory / "distribution"
    binary = stage_distribution_compiler(compiler, distribution)
    for tree in ("std", "core", "runtime"):
        shutil.copytree(root / tree, distribution / tree)
    std = distribution / "std"
    env = dict(KEEL_INSTALLED_ROOT=str(distribution), KEEL_SOURCE_ROOT=str(distribution),
               KEEL_STD_DIR=str(std), KOVA_STD_DIR=str(std))
    for name in ("libkeel_rt.a", "libkeel_crypto_rt.a", "libkova_rt_core.a"):
        if (compiler.parent / name).is_file():
            shutil.copy2(compiler.parent / name, binary.parent / name)
    return binary, std, env
