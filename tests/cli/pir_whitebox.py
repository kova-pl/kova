"""Stage compiler-importing PIR fixtures for CLI tests."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from stage_stage1_test_harness import stage_fixture, stage_whitebox


def stage_pir(compiler, directory, env):
    root = directory / "sources"
    binary, paths = stage_whitebox(compiler, root)
    return binary, root, dict(env, **paths, KEEL_SOURCE_ROOT=str(root))
