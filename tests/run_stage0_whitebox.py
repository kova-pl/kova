"""Run compiler-importing test fixtures in a staged Stage-0 distribution."""

import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile

from stage_stage1_test_harness import ROOT, seed_compiler_source, stage_fixture, stage_whitebox


def main():
    compiler = Path(sys.argv[1]).resolve()
    fixture = Path(sys.argv[2]).resolve()
    with tempfile.TemporaryDirectory(prefix="kova-stage0-whitebox-") as directory:
        root = Path(directory) / "sources"
        staged_compiler, env = stage_whitebox(compiler, root)
        entry = stage_fixture(root, fixture)
        models = root / "tests" / "models"
        shutil.copytree(ROOT / "tests" / "models", models)
        for path in models.rglob("*.kova"):
            path.write_text(seed_compiler_source(path.name, path.read_text(encoding="utf-8")), encoding="utf-8")
        environment = dict(os.environ, **env, KEEL_SOURCE_ROOT=str(root))
        return subprocess.run([str(staged_compiler), "test", str(entry), *sys.argv[3:]],
                              env=environment, cwd=ROOT).returncode


if __name__ == "__main__":
    sys.exit(main())
